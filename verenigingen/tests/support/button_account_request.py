"""Drive the Member form's user-account buttons to the created User (#3544).

The buttons queue an Account Creation Request instead of creating the User in the request. A test that needs
the User holds the RQ push back (a bench worker would otherwise race the test) and runs the job the button
enqueued, as the session user.
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe


class ButtonAccountJobs:
    def __init__(self, enqueue):
        self._enqueue = enqueue

    def run(self, member_name):
        """Run the enqueued account job of `member_name`'s request; return the member's User (or None)."""
        request = frappe.get_all(
            "Account Creation Request", {"source_record": member_name}, pluck="name", order_by="creation desc"
        )[0]
        job = [c.args[0] for c in self._enqueue.call_args_list if c.kwargs.get("request_name") == request][-1]
        frappe.get_attr(job)(request_name=request)
        return frappe.db.get_value("Member", member_name, "user")


@contextmanager
def held_button_account_jobs():
    # Mock justified: Infrastructure - the RQ push; the job is run explicitly through ButtonAccountJobs.run.
    with patch("frappe.enqueue") as enqueue:
        yield ButtonAccountJobs(enqueue)
