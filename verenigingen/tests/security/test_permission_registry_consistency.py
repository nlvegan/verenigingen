#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Permission Registry Consistency
===============================

`verenigingen/hooks/permissions.py` declares two dicts that together implement
row-level security, and their coverage is **disjoint, not overlapping**:

- ``permission_query_conditions`` — SQL injected into **list** queries.
  ``frappe/model/db_query.py`` calls ``frappe.has_permission`` *without* a doc,
  so a controller hook never runs for list views.
- ``has_permission`` — the **document**-level check. ``frappe.client.get`` calls
  ``doc.check_permission()`` (``frappe/client.py:104``), which never consults the
  query condition.

A doctype registered in only one dict is scoped in only one direction, and
nothing warned about it. Registering *only* the query condition is the dangerous
direction: lists look correctly scoped while ``GET /api/resource/<dt>/<name>`` is
governed by DocPerms alone. See issue #258.

What this module actually covers
--------------------------------

**Registry AGREEMENT — that the two key sets line up.** Two doctypes shipped with
that gap: ``Employee`` (#259) and ``Team`` (#257, PR #265).

**It does NOT cover handler CORRECTNESS**, and that distinction matters, because
the other two incidents in this defect family were not registry gaps at all —
both doctypes were registered in *both* dicts the whole time, and the bug was in
the handler body:

- **#191 (Project)** — ``get_project_permission_query_conditions`` returned ``""``
  for a role that should have been scoped, and ``""`` means UNRESTRICTED, not
  "no access".
- **#256 (Membership)** — ``has_membership_permission`` returned ``None`` (a hard
  DENY, see trap 1) and was then briefly "fixed" to ``return True``, a blanket
  grant on every Membership by name.

A green run here says the key sets agree. It does not say any handler is right.

Nor does it cover: doctypes in **neither** registry that arguably need both;
``has_website_permission`` (a third mechanism — frappe registers Address, erpnext
registers Project and others, and portal routes use it rather than either dict);
Server Script "Permission Query" rows (``db_query.py``); or ``frappe.get_all`` and
raw SQL, which bypass both registries by design.

Two traps that are load-bearing for anyone editing those hooks
--------------------------------------------------------------

1. **A falsy ``has_permission`` return is a hard DENY, not "no opinion".**
   ``frappe/permissions.py::has_controller_permissions`` does
   ``if not controller_permission: return bool(controller_permission)``. A hook
   whose fallback path returns ``None`` — however its docstring reads — locks out
   every non-admin and makes that doctype's DocPerms unreachable. The generic
   ``frappe-core-permissions`` skill advises "ALWAYS return None by default"; it
   is wrong for this Frappe version. This is what #256 did.

2. **A parameter not named ``ptype`` never receives the permission type.** Until #1778
   nine handlers named it ``permission_type`` and always saw None. Pinned (now: EVERY
   app handler must declare ``ptype``) by test_every_handler_receives_ptype below.

Handler resolvability (every dotted path imports and is callable) is already
asserted by ``verenigingen/tests/test_hooks_modules.py::TestPermissionHandlerResolution``
and is deliberately not repeated here.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

# Doctypes deliberately list-scoped WITHOUT a document-level check.
# Every entry needs a reason, so adding one is a deliberate act rather than a
# silent widening. Child tables are the only justified case: Frappe routes a
# child-table DOCUMENT check to the parent (frappe/permissions.py:120-129 ->
# has_child_permission), so the parent's has_permission governs reads by name.
# (The list direction is separate: frappe.client.get_list with a parent passes no
# child doc, so the parent hook does not run there -- which is exactly why these
# two keep their own query conditions.)
# test_child_table_exemptions_are_really_child_tables verifies the claim against
# the schema rather than trusting this comment.
DOC_CHECK_EXEMPTIONS = {
    "Chapter Member": "child table of Chapter; document reads governed by has_chapter_permission",
    "Team Member": "child table of Team; document reads governed by has_team_permission",
}

# Doctypes whose list is scoped here and whose single-document check is registered by ANOTHER app.
DOC_CHECK_ELSEWHERE = {
    "File": (
        "frappe's own has_permission hook decides a single File row: it follows the document the row is "
        "attached to, which for an Organization Document is that doctype's has_permission hook"
    ),
}

# Doctypes deliberately doc-checked WITHOUT list scoping.
LIST_SCOPE_EXEMPTIONS = {
    "Donation": (
        "read DocPerm is limited to the three roles in DONATION_READ_ROLES, so the role "
        "layer denies everyone else before a list query is reached. Donations are "
        "staff/admin-only (#1567): the board-member and own-record branches of "
        "has_donation_permission, and the unregistered get_donation_permission_query, were "
        "dead code (a controller hook can only deny, never grant) and are deleted. A list "
        "query condition cannot simply be added back, because `Verenigingen Webhook User` "
        "is not in Roles.ADMIN_ROLES and would fall through to `1=0`."
    ),
    # #2562: the has_permission entry on these two is has_unforged_owner, a guard against an owner
    # the client posted through run_doc_method(docs=...). It scopes nothing: list views are governed
    # by the DocPerm rows, where an `if_owner` row already filters a list to the caller's own rows.
    "Donation Campaign": "has_unforged_owner is a forged-owner guard, not a scope; DocPerm if_owner scopes lists",
    "Contribution Amendment Request": (
        "has_unforged_owner is a forged-owner guard, not a scope; DocPerm if_owner scopes lists"
    ),
}

# The premise the Donation exemption rests on. Asserted, not trusted: DocPerms are
# editable from the Role Permission Manager with no code change, and the moment a
# fourth role gains read, the exemption is wrong and Donation needs its query.
DONATION_READ_ROLES = {
    "System Manager",
    "Verenigingen Administrator",
    "Verenigingen Webhook User",
}

# Install runs setup_public_document_creator, which DELIBERATELY gives this role read/write/create
# on Donation (public donation forms create Donor and Donation as that account), so it is tolerated
# here. That is not a statement that the grant is safe: it has no if_owner restriction, and Donation
# has no list query, so the account lists every Donation (#1670). What keeps that unreachable is
# that the account holds no credential and is refused at login and on every request
# (public_document_creator_setup.refuse_public_creator_authentication). The row is a Custom DocPerm:
# present on a fresh install, deleted by
# test_public_document_creator_setup's teardown, so it is an OPTIONAL reader. Any other extra
# reader, or a lost required reader, still breaks the premise.
PUBLIC_CREATOR_ROLE = "Verenigingen Public Document Creator"


def _donation_premise_violation(read_roles):
    """Why Donation's read roles no longer support the list-scope exemption, or None."""
    read_roles = set(read_roles)
    extra = read_roles - DONATION_READ_ROLES - {PUBLIC_CREATOR_ROLE}
    if extra:
        return f"unexpected readers: {sorted(extra)}"
    missing = DONATION_READ_ROLES - read_roles
    if missing:
        return f"required readers missing: {sorted(missing)}"
    return None


def _app_hooks(hook_name):
    """The MERGED hook map frappe actually consults, narrowed to this app's handlers.

    Reading the module dicts directly would be subtly wrong in three ways:
    a future entry added in hooks/__init__.py rather than hooks/permissions.py would
    leave the test asserting on a stale object; a doctype scoped by ANOTHER app would
    be reported as this app's gap; and the "*" bucket would be invisible.
    """
    merged = frappe.get_hooks(hook_name) or {}
    return {
        doctype: [p for p in paths if p.startswith("verenigingen.")]
        for doctype, paths in merged.items()
        if any(p.startswith("verenigingen.") for p in paths)
    }


class TestPermissionRegistryConsistency(FrappeTestCase):
    """The two registries must agree, or a doctype is scoped in one direction only."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.query_registry = _app_hooks("permission_query_conditions")
        cls.doc_registry = _app_hooks("has_permission")

    def test_no_wildcard_registration(self):
        """A "*" entry would apply to every doctype and make the checks below meaningless."""
        for label, registry in (("query", self.query_registry), ("has_permission", self.doc_registry)):
            with self.subTest(registry=label):
                self.assertNotIn(
                    "*",
                    registry,
                    f"this app registers a wildcard {label} handler; the per-doctype reasoning "
                    "in this module no longer describes what is in effect",
                )

    def test_every_list_scoped_doctype_has_a_document_level_check(self):
        """The dangerous direction: scoped lists, unscoped documents.

        This is the assertion that would have caught Employee (#259) and Team (#257).
        """
        missing = (
            set(self.query_registry)
            - set(self.doc_registry)
            - set(DOC_CHECK_EXEMPTIONS)
            - set(DOC_CHECK_ELSEWHERE)
        )

        self.assertFalse(
            missing,
            f"{sorted(missing)} have a permission_query_conditions entry but no has_permission "
            "entry, so their list views are scoped while any single document is readable by "
            "name through DocPerms alone. Register a has_permission handler, or add the "
            "doctype to DOC_CHECK_EXEMPTIONS with a reason.",
        )

    def test_every_doc_checked_doctype_has_list_scoping(self):
        """The other direction is usually harmless, but it should still be deliberate.

        A doc-level check with no query condition means list views fall back to
        DocPerms. That is safe only when the role layer is already narrow enough,
        which is a fact about DocPerms and can change without anyone touching this file.
        """
        missing = set(self.doc_registry) - set(self.query_registry) - set(LIST_SCOPE_EXEMPTIONS)

        self.assertFalse(
            missing,
            f"{sorted(missing)} have a has_permission entry but no permission_query_conditions "
            "entry, so their list views are governed by DocPerms alone. Register a query "
            "condition, or add the doctype to LIST_SCOPE_EXEMPTIONS with a reason.",
        )

    def test_child_table_exemptions_are_really_child_tables(self):
        """Verify the exemption's stated reason against the schema.

        The exemption rests on Frappe delegating a child-table check to the parent
        (has_child_permission). If one of these ever stops being `istable`, the
        delegation stops with it and the exemption becomes a hole.
        """
        self.assertTrue(DOC_CHECK_EXEMPTIONS, "exemption list is empty; this test would assert nothing")

        for doctype, reason in DOC_CHECK_EXEMPTIONS.items():
            with self.subTest(doctype=doctype):
                self.assertTrue(
                    frappe.db.get_value("DocType", doctype, "istable"),
                    f"{doctype} is exempted as a child table ({reason}) but istable is not set, "
                    "so nothing governs it at document level",
                )

    def test_the_exemption_for_a_check_registered_elsewhere_names_a_real_hook(self):
        """Control for DOC_CHECK_ELSEWHERE: the merged hook map really holds that app's document check."""
        merged = frappe.get_hooks("has_permission") or {}
        for doctype, reason in DOC_CHECK_ELSEWHERE.items():
            with self.subTest(doctype=doctype):
                self.assertTrue(
                    [p for p in merged.get(doctype, []) if not p.startswith("verenigingen.")],
                    f"{doctype} is exempted ({reason}) but no other app registers a has_permission for it",
                )

    def test_donation_exemption_premise_still_holds(self):
        """The Donation exemption is only valid while its DocPerm stays narrow.

        Unlike the child-table exemptions, this one rests on a fact that is editable
        from the Role Permission Manager UI with no code change. Assert it, so the
        exemption invalidates itself instead of quietly becoming wrong.
        """
        read_roles = {perm.role for perm in frappe.get_meta("Donation").permissions if perm.read}

        self.assertIsNone(
            _donation_premise_violation(read_roles),
            "Donation's read DocPerm changed. The LIST_SCOPE_EXEMPTIONS entry assumes the role "
            "layer denies everyone but these roles, so Donation needs no query condition. That "
            "is no longer true: either add and register a Donation list query condition "
            "(read the exemption note first, it must not deny the webhook account) or "
            "update DONATION_READ_ROLES and the reasoning.",
        )

    def test_donation_premise_check_discriminates(self):
        # Control for the check above, through the SAME function the premise test calls.
        creator = {PUBLIC_CREATOR_ROLE}
        self.assertIsNone(_donation_premise_violation(DONATION_READ_ROLES))
        self.assertIsNone(_donation_premise_violation(DONATION_READ_ROLES | creator))
        self.assertIn("Verenigingen Staff", _donation_premise_violation(DONATION_READ_ROLES | {"Verenigingen Staff"}))
        self.assertIn(
            "Verenigingen Webhook User",
            _donation_premise_violation((DONATION_READ_ROLES - {"Verenigingen Webhook User"}) | creator),
        )

    def test_exemptions_are_filed_in_the_right_direction_and_not_stale(self):
        """An exemption must describe a gap that actually exists, in the dict that has it.

        Three failure modes, all silent without this: an exemption for a doctype in
        neither registry (leftover, and it pre-authorises the next doctype to reuse the
        name); an exemption filed in the wrong direction; and a redundant one, where the
        doctype has since gained the entry it was exempted from needing.
        """
        registered = set(self.query_registry) | set(self.doc_registry)

        stale = (set(DOC_CHECK_EXEMPTIONS) | set(LIST_SCOPE_EXEMPTIONS)) - registered
        self.assertFalse(
            stale, f"{sorted(stale)} are exempted but appear in neither registry; drop the exemption"
        )

        misfiled = set(DOC_CHECK_EXEMPTIONS) - set(self.query_registry)
        self.assertFalse(
            misfiled,
            f"{sorted(misfiled)} are in DOC_CHECK_EXEMPTIONS (which excuses a MISSING doc check) "
            "but have no query condition either; they belong in neither dict as written",
        )

        redundant = set(DOC_CHECK_EXEMPTIONS) & set(self.doc_registry)
        self.assertFalse(
            redundant,
            f"{sorted(redundant)} now HAVE a has_permission entry, so the exemption is obsolete "
            "and hides them from the check; remove it",
        )

        misfiled_list = set(LIST_SCOPE_EXEMPTIONS) - set(self.doc_registry)
        self.assertFalse(
            misfiled_list,
            f"{sorted(misfiled_list)} are in LIST_SCOPE_EXEMPTIONS but have no has_permission entry",
        )

        redundant_list = set(LIST_SCOPE_EXEMPTIONS) & set(self.query_registry)
        self.assertFalse(
            redundant_list,
            f"{sorted(redundant_list)} now HAVE a query condition, so the exemption is obsolete",
        )

    def test_every_handler_receives_ptype(self):
        """Every has_permission handler of this app must declare `ptype` (#1778).

        has_controller_permissions calls frappe.call(method, doc=doc, ptype=ptype, ...)
        and frappe.call's get_newargs drops kwargs the callee does not declare. A handler
        naming the parameter `permission_type` always saw None, so
        `_check_service_account_permission` evaluated every service-account check as READ.

        This test used to pin the OPPOSITE partition (nine handlers deliberately kept on
        `permission_type`, so webhook answers for write/delete would not change). #1778
        reversed that, and the evidence that the old premise was wrong rather than this
        test being baselined to green: it protected a defect (delete/submit by the webhook
        role were answered from its read row); the one branch that reads the value was
        audited handler by handler, and a probe of 15 doctypes x 10 rights on veg11 gave
        identical webhook answers on the fix and on develop, i.e. no legitimate operation
        is refused. The control that fails if a handler regresses is below: the set is
        derived from the runtime registry, so a new handler on the old name reddens it.
        """
        supplied = {"doc": None, "user": "Administrator", "ptype": "write"}

        blind = {}
        for doctype, paths in self.doc_registry.items():
            for dotted_path in paths:
                handler = frappe.get_attr(dotted_path)
                if "ptype" not in frappe.get_newargs(handler, supplied):
                    blind[doctype] = dotted_path

        self.assertGreaterEqual(len(self.doc_registry), 15, "registry unexpectedly small")
        self.assertEqual(
            blind,
            {},
            "these has_permission handlers never receive the real ptype (frappe.call drops "
            "undeclared kwargs); name the parameter `ptype`",
        )
