"""The one EndToEndId convention for our pain.008 collections (#4002).

The pain.008 generator writes an EndToEndId, the bank echoes it back as
``OrgnlEndToEndId`` in the pain.002 status report, and the status handlers turn it back into
a Sales Invoice name. The two ends used to carry their own copy of the format (``INV-`` on
the way out, ``E2E-`` on the way back), so no real status report ever matched.

Both ends import this module, and tests derive their pain.002 from the generator's output.
"""

END_TO_END_ID_PREFIX = "INV-"


def build_end_to_end_id(invoice_name):
    """EndToEndId for a collection of ``invoice_name``.

    The prefix is ALWAYS added, even to a name that already starts with it: skipping it for
    such names would make ``INV-001`` (the invoice) and ``INV-`` + ``001`` indistinguishable
    when the id is read back.
    """
    return f"{END_TO_END_ID_PREFIX}{invoice_name}"


def invoice_name_from_end_to_end_id(end_to_end_id):
    """The invoice name ``build_end_to_end_id`` made ``end_to_end_id`` from, or None.

    None for an id this app did not write (wrong prefix, or nothing after the prefix).
    """
    end_to_end_id = (end_to_end_id or "").strip()
    if not end_to_end_id.startswith(END_TO_END_ID_PREFIX):
        return None
    return end_to_end_id[len(END_TO_END_ID_PREFIX) :] or None
