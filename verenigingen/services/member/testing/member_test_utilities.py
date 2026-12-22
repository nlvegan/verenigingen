"""
Member Testing Utilities - Comprehensive test suites for Member functionality.

This module contains testing utilities extracted from member.py to maintain clean
separation between production code and testing/debugging tools.

ERROR HANDLING PATTERN: OperationResult Pattern
===============================================
All API methods return OperationResult[Dict] with type-safe error handling.
Never throws exceptions - all errors returned as OperationResult.fail().

Methods:
- run_member_form_functionality: Returns OperationResult[Dict] (test execution results)

Migration Status: ✅ COMPLETE (2025-11-25)
- All API methods migrated from dict-based to OperationResult pattern
- Consistent error handling with comprehensive metadata
- Type-safe error handling preserved across all test utilities

See: docs/patterns/OPERATION_RESULT_PATTERN.md

Functions:
    - run_member_form_functionality(): Test Member form loading and functionality
"""

from typing import Any, Dict

import frappe
from frappe import _
from frappe.utils import now_datetime, today

from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.operation_result import OperationResult


class MemberTestUtilitiesService(StatelessService):
    """Service providing logging and metrics for member test utilities."""

    def __init__(self) -> None:
        """Initialize the member test utilities service."""
        super().__init__(service_name="MemberTestUtilitiesService")


def _get_service() -> MemberTestUtilitiesService:
    """Get service instance for logging."""
    return MemberTestUtilitiesService()


def run_member_form_functionality(member_name) -> OperationResult[Dict[str, Any]]:
    """Test Member form loading and functionality.

    Extracted from member.py test method. Tests form loading, onload method,
    address optimization and field content validation.

    Args:
        member_name (str): Name of member to test

    Returns:
        OperationResult[Dict]: Test results with status, tests performed, and any errors
    """
    try:
        member = frappe.get_doc("Member", member_name)
        results = {"status": "success", "member_name": member.name, "tests": [], "errors": []}

        # Test 1: Onload method
        try:
            member.onload()
            results["tests"].append(
                {"test": "onload() method", "status": "passed", "message": "Executed without errors"}
            )
        except Exception as e:
            results["tests"].append(
                {"test": "onload() method", "status": "failed", "message": f"Error: {str(e)}"}
            )
            results["errors"].append(f"Onload error: {str(e)}")

        # Test 2: Address optimization functionality
        try:
            if hasattr(member, "get_other_members_at_address"):
                other_members = member.get_other_members_at_address()
                count = len(other_members) if other_members else 0
                results["tests"].append(
                    {
                        "test": "Address optimization",
                        "status": "passed",
                        "message": f"Found {count} other members",
                    }
                )
            else:
                results["tests"].append(
                    {"test": "Address optimization", "status": "failed", "message": "Method not found"}
                )
        except Exception as e:
            results["tests"].append(
                {"test": "Address optimization", "status": "failed", "message": f"Error: {str(e)}"}
            )
            results["errors"].append(f"Address optimization error: {str(e)}")

        # Test 3: HTML field updates
        try:
            if hasattr(member, "update_other_members_at_address_display"):
                member.update_other_members_at_address_display()
                results["tests"].append(
                    {
                        "test": "Address display update",
                        "status": "passed",
                        "message": "Completed successfully",
                    }
                )
            else:
                results["tests"].append(
                    {"test": "Address display update", "status": "failed", "message": "Method not found"}
                )
        except Exception as e:
            results["tests"].append(
                {"test": "Address display update", "status": "failed", "message": f"Error: {str(e)}"}
            )
            results["errors"].append(f"Display update error: {str(e)}")

        # Test 4: Check field content
        try:
            field_content = getattr(member, "other_members_at_address", None)
            if field_content:
                results["tests"].append(
                    {"test": "Address links display", "status": "passed", "message": "Field has content"}
                )
            else:
                results["tests"].append(
                    {"test": "Address links display", "status": "warning", "message": "Field is empty"}
                )
        except Exception as e:
            results["tests"].append(
                {"test": "Address links display", "status": "failed", "message": f"Error: {str(e)}"}
            )

        # Return success with all test results
        test_passed_count = len([t for t in results["tests"] if t["status"] == "passed"])
        total_tests = len(results["tests"])

        return OperationResult.ok(
            results, message=f"Member form test completed: {test_passed_count}/{total_tests} tests passed"
        )

    except frappe.DoesNotExistError:
        return OperationResult.fail(
            _("Member not found"),
            errors=[f"Member {member_name} does not exist"],
            status="error",
            member_name=member_name,
            tests=[],
            context={"operation": "member_form_test", "params": {"member_name": member_name}},
        )
    except frappe.PermissionError:
        return OperationResult.fail(
            _("Insufficient permissions to access member"),
            errors=["Permission denied"],
            status="error",
            member_name=member_name,
            tests=[],
            context={"operation": "member_form_test", "params": {"member_name": member_name}},
        )
    except Exception as e:
        _get_service().logger.error(f"Error in member form functionality test: {str(e)}")
        return OperationResult.fail(
            _("An error occurred while testing member form functionality. Please contact support."),
            errors=[str(e)],
            status="error",
            member_name=member_name,
            tests=[],
            context={"operation": "member_form_test", "params": {"member_name": member_name}},
        )
