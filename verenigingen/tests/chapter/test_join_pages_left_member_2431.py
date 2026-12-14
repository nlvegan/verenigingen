"""#2431: a member whose Chapter Member row is disabled (they LEFT) is not "already a member".

The three join entry points (api.chapter_join.get_chapter_join_context, the /chapter_join page and
the /verenigingen/join-chapter page) treated the mere existence of a Chapter Member row as
membership. The canonical rule is enabled AND status Active (#2528, #2704). Chapter Join Request
.validate_not_already_member had the same blind spot, so the page fix alone would still have
refused the POST.

Real flow: the row is written by Chapter.add_member and left by Chapter.remove_member
(permanent=False), exactly as the member's own "leave" does. No db.set_value stands in for either.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestJoinPagesLeftMember2431(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._form_dict = frappe.form_dict
        self._request = getattr(frappe.local, "request", None)
        self.chapter = self.create_test_chapter(
            chapter_name=f"TEST 2431 Chapter {frappe.generate_hash()[:6]}", region="Test Region 2431"
        )
        self.left = self._member_with_user_2431("left")
        self.current = self._member_with_user_2431("current")

        self._chapter_doc().add_member(self.left.member.name)
        self._chapter_doc().remove_member(self.left.member.name, leave_reason="moved away")
        self._chapter_doc().add_member(self.current.member.name)

    def tearDown(self):
        frappe.form_dict = self._form_dict
        frappe.local.request = self._request
        super().tearDown()

    def _chapter_doc(self):
        return frappe.get_doc("Chapter", self.chapter.name)

    def _member_with_user_2431(self, tag):
        email = f"jp2431-{tag}-{frappe.generate_hash()[:8]}@example.com"
        member = self.create_test_member(first_name="Jp", last_name=tag, email=email, birth_date="1990-01-01")
        member.db_set("status", "Active")
        self.create_test_user_with_roles(email=email, roles=["Verenigingen Member"])
        member.db_set("user", email)
        return frappe._dict(member=member, user=email)

    def _row_2431(self, who):
        return frappe.db.get_value(
            "Chapter Member",
            {"parent": self.chapter.name, "member": who.member.name},
            ["enabled", "status"],
            as_dict=True,
        )

    def _page_ctx_2431(self, module, who, method="GET", **form):
        from werkzeug.test import EnvironBuilder
        from werkzeug.wrappers import Request

        frappe.form_dict = frappe._dict({"chapter": self.chapter.name, **form})
        frappe.local.request = Request(EnvironBuilder(method=method, path="/x").get_environ())
        ctx = frappe._dict()
        with self.as_user(who.user):
            module.get_context(ctx)
        return ctx

    def _modules_2431(self):
        from verenigingen.templates.pages import chapter_join
        from verenigingen.templates.pages.verenigingen import join_chapter

        return {"/chapter_join": chapter_join, "/verenigingen/join-chapter": join_chapter}

    def test_fixture_is_the_state_under_test(self):
        """Control on the fixture: the leaver's row is disabled, the current member's is live."""
        left_row = self._row_2431(self.left)
        self.assertEqual(left_row.enabled, 0)
        current_row = self._row_2431(self.current)
        self.assertEqual((current_row.enabled, current_row.status), (1, "Active"))

    def test_api_context_left_member_is_not_already_member(self):
        from verenigingen.api.chapter_join import get_chapter_join_context

        with self.as_user(self.left.user):
            result = get_chapter_join_context(self.chapter.name)
        self.assertTrue(result["success"], msg=result)
        self.assertFalse(result["data"]["already_member"])

    def test_api_context_current_member_is_still_already_member(self):
        from verenigingen.api.chapter_join import get_chapter_join_context

        with self.as_user(self.current.user):
            result = get_chapter_join_context(self.chapter.name)
        self.assertTrue(result["data"]["already_member"])

    def test_pages_left_member_is_not_already_member(self):
        for route, module in self._modules_2431().items():
            with self.subTest(route=route):
                ctx = self._page_ctx_2431(module, self.left)
                self.assertFalse(ctx.already_member)

    def test_pages_current_member_is_still_already_member(self):
        for route, module in self._modules_2431().items():
            with self.subTest(route=route):
                ctx = self._page_ctx_2431(module, self.current)
                self.assertTrue(ctx.already_member)

    def _assert_left_member_files_rejoin_2431(self, route):
        """The POST, not just the banner: the request is filed (Pending, submitted)."""
        ctx = self._page_ctx_2431(
            self._modules_2431()[route],
            self.left,
            method="POST",
            introduction="Back in town.",
            website_url="https://example.org",
        )
        self.assertTrue(ctx.get("join_success"), msg=ctx.get("join_error"))
        rows = frappe.get_all(
            "Chapter Join Request",
            filters={"member": self.left.member.name, "chapter": self.chapter.name},
            fields=["status", "docstatus"],
        )
        self.assertEqual([(r.status, r.docstatus) for r in rows], [("Pending", 1)])

    def test_left_member_can_file_a_rejoin_request_chapter_join(self):
        self._assert_left_member_files_rejoin_2431("/chapter_join")

    def test_left_member_can_file_a_rejoin_request_join_chapter(self):
        self._assert_left_member_files_rejoin_2431("/verenigingen/join-chapter")

    def test_api_join_chapter_accepts_a_left_member(self):
        from verenigingen.api.chapter_join import join_chapter

        with self.as_user(self.left.user):
            result = join_chapter(self.chapter.name, "Back in town")
        self.assertTrue(result["success"], msg=result)

    def test_current_member_post_is_still_refused(self):
        self.expectErrorLog("Chapter Join Request Error")
        self.expectErrorLog("Error in chapter join request")
        ctx = self._page_ctx_2431(
            self._modules_2431()["/chapter_join"], self.current, method="POST", introduction="Again"
        )
        self.assertFalse(ctx.get("join_success"))
        self.assertEqual(
            frappe.get_all("Chapter Join Request", filters={"member": self.current.member.name}), []
        )

    # ----- enabled-only wrong fixes: Pending / Inactive rows with enabled=1 -----

    def _member_with_row_2431(self, tag, status):
        """A member whose enabled=1 row has `status`. Pending is written by the real
        Chapter.request_to_join; Inactive has no real writer (add_member derives enabled=0 for it,
        #1547), so that one is stamped with db_set: a probe shortcut for the legacy
        enabled=1/Inactive combination, not a flow."""
        who = self._member_with_user_2431(tag)
        if status == "Pending":
            self._chapter_doc().member_manager.request_to_join(who.member.name, introduction="hi", notify=False)
        else:
            self._chapter_doc().add_member(who.member.name)
            frappe.db.set_value(
                "Chapter Member",
                {"parent": self.chapter.name, "member": who.member.name},
                "status",
                status,
            )
        row = self._row_2431(who)
        self.assertEqual((row.enabled, row.status), (1, status))
        return who

    def test_enabled_pending_row_blocks_banner_api_and_validator(self):
        from verenigingen.api.chapter_join import get_chapter_join_context

        who = self._member_with_row_2431("pending", "Pending")
        with self.as_user(who.user):
            self.assertTrue(get_chapter_join_context(self.chapter.name)["data"]["already_member"])
        for route, module in self._modules_2431().items():
            with self.subTest(route=route):
                self.assertTrue(self._page_ctx_2431(module, who).already_member)
        self.expectErrorLog("Chapter Join Request Error")
        self.expectErrorLog("Error in chapter join request")
        ctx = self._page_ctx_2431(
            self._modules_2431()["/chapter_join"], who, method="POST", introduction="Again"
        )
        self.assertFalse(ctx.get("join_success"))
        self.assertEqual(frappe.get_all("Chapter Join Request", filters={"member": who.member.name}), [])

    def test_enabled_inactive_row_is_not_blocked_pinned(self):
        """Pinned: an enabled row with status Inactive counts as neither active nor pending in
        the banner or the validator, so the member may file. (Approval then meets add_member's
        'already_exists' branch; that legacy combination is #1547's territory, not this PR's.)"""
        from verenigingen.api.chapter_join import get_chapter_join_context

        who = self._member_with_row_2431("inactive", "Inactive")
        with self.as_user(who.user):
            self.assertFalse(get_chapter_join_context(self.chapter.name)["data"]["already_member"])
        for route, module in self._modules_2431().items():
            with self.subTest(route=route):
                self.assertFalse(self._page_ctx_2431(module, who).already_member)
        ctx = self._page_ctx_2431(
            self._modules_2431()["/chapter_join"], who, method="POST", introduction="Back"
        )
        self.assertTrue(ctx.get("join_success"), msg=ctx.get("join_error"))
