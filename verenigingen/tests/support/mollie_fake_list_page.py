"""One page of a Mollie list for fake SDKs: iterates its items and has no next page (#4115)."""


class FakeListPage(list):
    def get_next(self):
        return None
