# Copyright (c) 2025, Frappe Technologies and contributors
# For license information, please see license.txt

"""
ChapterValidationService - Chapter validation and auto-fix logic

This service handles automatic field correction for Chapter records (required field auto-fixing).

Extracted from chapter.py:
- _auto_fix_required_fields() - Lines 636-668 (34 LOC)

Architecture:
- Static methods for stateless operations
- Chapter document passed as parameter
- Comprehensive error handling with logging

Who may change the national chapter's board table is decided by
services/chapter/board_table_write_rule.py; a Verenigingen Administrator may edit that chapter.
"""

from typing import TYPE_CHECKING

import frappe
from frappe import _

from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.constants import Roles

if TYPE_CHECKING:
    from frappe.model.document import Document


class ChapterValidationService(StatelessService):
    """
    Service for auto-fixing required fields of Chapter records.

    This service handles:
    - Required field auto-fixing for test and production data
    """

    def __init__(self) -> None:
        """Initialize the chapter validation service."""
        super().__init__(service_name="ChapterValidationService")

    def auto_fix_required_fields(self, chapter_doc: "Document") -> None:
        """
        Auto-fix missing required fields if possible to prevent validation errors.

        Auto-Fix Rules:
            - Region: never guessed (#4215, #4356); a missing region is refused by the
              mandatory check
            - Introduction: Set placeholder text for unpublished chapters without introduction

        Args:
            chapter_doc: Chapter document instance

        Business Logic:
            - The chapter name is never sniffed (#4215, #4356)
            - Only fix introduction if chapter is unpublished

        Example:
            >>> ChapterValidationService.auto_fix_required_fields(chapter_doc)
            # Automatically fixes missing region and introduction fields
        """
        try:
            # Auto-fix missing status. Chapter.status is reqd=1 with default
            # 'Active' in the JSON, but Frappe applies field defaults at the
            # form layer — not for frappe.get_doc({...}).insert(). Without this,
            # raw-dict test fixtures fail with MandatoryError in setUpClass.
            if not chapter_doc.status:
                chapter_doc.status = "Active"

            # Auto-fix missing status on Chapter Member child rows. Chapter Member.status
            # is reqd=1 with JSON default 'Active', but Frappe (v16) only applies field
            # defaults at the form layer — not for child rows appended via
            # parent.append({...}) / get_doc({...}) without an explicit status, and child
            # controller validate() is never invoked by Frappe. The parent's validate()
            # runs before the mandatory check, so default member-row status here. 'Active'
            # is the correct initial state for a member on a chapter roster.
            for member_row in chapter_doc.get("members") or []:
                if not member_row.status:
                    member_row.status = "Active"

            # No region auto-fix (#4356): "Unspecified Region" is no Region row, and a value
            # written here is never link-checked on this save, so the next save died with
            # LinkValidationError. A regionless chapter is refused by the mandatory check.

            # Auto-fix missing introduction for unpublished chapters
            if not chapter_doc.introduction and not chapter_doc.published:
                chapter_doc.introduction = "Chapter introduction will be added soon."
                self.logger.info(
                    f"Auto-fixed missing introduction for chapter {getattr(chapter_doc, 'name', 'unnamed')}"
                )

        except Exception as e:
            self.logger.error(f"Error auto-fixing chapter fields: {str(e)}")


def get_chapter_validation_service() -> ChapterValidationService:
    """Get singleton instance of ChapterValidationService"""
    return ChapterValidationService()
