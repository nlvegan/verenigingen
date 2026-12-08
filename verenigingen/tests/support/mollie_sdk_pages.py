"""A fake Mollie SDK list page, for tests that fake ``<resource>.list()`` at the SDK boundary.

The real SDK returns a page object: iterating it yields that page's items, and ``get_next()``
returns the next page or ``None``. Code that reads every page (``MollieClient.list_mandates``,
``MandateSyncUtility._fetch_mandates_for_all_customers``; #3917/#3921) calls ``get_next()``,
so a fake that returns a bare ``list`` breaks it with an AttributeError that only a fake can
cause. Return ``SdkPage(items)`` for a single page, or ``SdkPage(items, next_page=...)`` to chain.
"""


class SdkPage(list):
    """One page of an SDK list: a list of items plus ``get_next()``."""

    def __init__(self, items=(), next_page=None):
        super().__init__(items)
        self._next_page = next_page

    def get_next(self):
        return self._next_page
