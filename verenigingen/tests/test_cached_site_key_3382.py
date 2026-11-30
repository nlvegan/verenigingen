"""#3382: ``performance_utils.cached`` must carry the site in its key.

``CacheManager._cache`` is a class-level dict, so it outlives the request and is
shared by every site one worker serves. The key was module.name + hash(args), so
a value read on site A (a chapter's member e-mails, a volunteer record) was served
on site B whenever both sites were asked about the same argument.

USER: no user segment is added, deliberately. Every live ``@cached`` caller
(``get_user_volunteer_record_optimized``, ``get_user_chapter_memberships_optimized``)
takes the user's e-mail as an ARGUMENT, so it is already in the key, and
``_fetch_chapter_member_emails`` is chapter-scoped with its permission check outside
the cached body (#782). ``test_a_per_user_value_is_not_served_to_another_user`` pins that.

SITE SWAP (stated, not hidden): one DB connection, so "site B" is a relabelled
``frappe.local.site``. This proves the key carries the site, not a real second
connection. Mirrors the keying shape of #3399 (``frappe.local.site`` in the key).
"""

import unittest

import frappe

from verenigingen.utils.performance_utils import CacheManager, cached

SITE_A = "site-a-3382.example"
SITE_B = "site-b-3382.example"


class TestCachedIsSiteScoped(unittest.TestCase):
    def setUp(self):
        original = frappe.local.site
        self.addCleanup(setattr, frappe.local, "site", original)
        CacheManager.clear()
        self.addCleanup(CacheManager.clear)
        # Per-site "database": same argument, different answer on each site.
        self.db = {SITE_A: "row-from-A", SITE_B: "row-from-B"}
        self.calls = []

    def _lookup(self, arg):
        self.calls.append((frappe.local.site, arg))
        return f"{arg}:{self.db[frappe.local.site]}"

    def test_default_key_does_not_serve_site_a_value_on_site_b(self):
        fn = cached(ttl=300)(self._lookup)
        frappe.local.site = SITE_A
        self.assertEqual(fn("Amsterdam"), "Amsterdam:row-from-A")
        frappe.local.site = SITE_B
        self.assertEqual(fn("Amsterdam"), "Amsterdam:row-from-B")
        self.assertEqual(len(self.calls), 2)

    def test_key_func_branch_is_site_scoped_too(self):
        fn = cached(ttl=300, key_func=lambda arg: f"custom:{arg}")(self._lookup)
        frappe.local.site = SITE_A
        self.assertEqual(fn("Amsterdam"), "Amsterdam:row-from-A")
        frappe.local.site = SITE_B
        self.assertEqual(fn("Amsterdam"), "Amsterdam:row-from-B")

    def test_control_same_site_twice_is_a_hit(self):
        fn = cached(ttl=300)(self._lookup)
        frappe.local.site = SITE_A
        fn("Amsterdam")
        fn("Amsterdam")
        self.assertEqual(len(self.calls), 1)

    def test_a_per_user_value_is_not_served_to_another_user(self):
        """The user is already in the key via the e-mail argument (same site)."""
        fn = cached(ttl=300)(self._lookup)
        frappe.local.site = SITE_A
        self.assertEqual(fn("alice@example.com"), "alice@example.com:row-from-A")
        self.assertEqual(fn("bob@example.com"), "bob@example.com:row-from-A")
        self.assertEqual(len(self.calls), 2)

    def test_live_caller_chapter_member_emails_is_site_scoped(self):
        """Real DB, real @cached caller: each site gets its own entry, prefixed by its site."""
        from verenigingen.api import chapter_dashboard_api as api

        chapter = f"NoSuchChapter-3382-{frappe.generate_hash(length=6)}"
        for site in (SITE_A, SITE_B):
            frappe.local.site = site
            self.assertEqual(api._fetch_chapter_member_emails(chapter), [])
        mine = [k for k in CacheManager._cache if "_fetch_chapter_member_emails" in k]
        self.assertEqual(len(mine), 2, mine)
        self.assertTrue(any(k.startswith(f"{SITE_A}:") for k in mine), mine)
        self.assertTrue(any(k.startswith(f"{SITE_B}:") for k in mine), mine)
