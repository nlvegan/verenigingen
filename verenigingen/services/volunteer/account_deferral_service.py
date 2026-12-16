"""
A Volunteer inserted by a public application gets no account until it is approved (#4245).

`api/volunteer_application.py` inserts the Volunteer on behalf of a Guest, for an email nobody has
verified, inside `secure_user_context(<creation user>)`. Without this, `Volunteer.after_insert`
queued an Account Creation Request (and so a User with Volunteer/Employee roles) before any review.
The endpoint marks the document; `after_insert` asks here and skips the queueing quietly.

The marker is a per-document flag, not a session test: the session user inside the insert is the
creation user, never Guest, and a Volunteer created by desk staff, an import, or the approval of a
membership application (`materialise_member`) must keep queueing as before.
"""

DEFERRED_FLAG = "account_deferred_until_approval"


def defer_account_until_approval(volunteer):
    """Mark an unsaved Volunteer so its insert queues no Account Creation Request."""
    volunteer.flags[DEFERRED_FLAG] = True


def account_is_deferred(volunteer):
    return bool(volunteer.flags.get(DEFERRED_FLAG))
