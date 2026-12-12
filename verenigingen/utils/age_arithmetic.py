"""Pure age arithmetic. Leaf module: imports nothing from this app.

It lives here, not in services/, so that both utils/validation_utilities.py
(AgeValidator) and services/member/utils/member_age_service.py can import it at
module scope without a utils <-> services cycle (#675).
"""


def completed_years(born, reference):
    """Completed calendar years between two dates.

    Never a days/365.25 float, which dips ~0.002 below the integer on the person's
    own birthday (#657). A Feb 29 birthday counts as passed on Mar 1 in non-leap years.
    """
    return reference.year - born.year - ((reference.month, reference.day) < (born.month, born.day))
