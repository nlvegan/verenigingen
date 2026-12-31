"""The index that the locking reads of a membership cancellation force (#4864).

A sync only runs ``on_doctype_update`` for a DocType whose definition changed.
"""

from verenigingen.verenigingen.doctype.membership import membership
from verenigingen.verenigingen.doctype.membership_dues_schedule import membership_dues_schedule


def execute():
    membership.on_doctype_update()
    membership_dues_schedule.on_doctype_update()
