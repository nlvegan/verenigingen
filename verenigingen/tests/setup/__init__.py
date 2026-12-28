"""
Test setup hooks for Verenigingen app.

This module provides the before_tests hook that ensures ERPNext test fixtures
(Company, etc.) are created before our tests run.
"""

import frappe

from verenigingen.tests.harness_logger import get_harness_logger

# Not `frappe.logger()`: that one sits at ERROR under `bench run-tests`, so every
# warning below was discarded. See verenigingen/tests/harness_logger.py.
logger = get_harness_logger("setup")

# Marks the workflow-action-email no-op so the patch can be recognised whichever
# of its two application sites installed it. See disable_workflow_action_emails.
_NOOP_MARKER = "_verenigingen_test_noop"


def disable_workflow_action_emails():
    """Neutralize synchronous workflow-action emails for the whole test run.

    Frappe's ``process_workflow_actions()`` enqueues ``send_workflow_action_email``
    with ``now=frappe.in_test``, so in test mode it runs SYNCHRONOUSLY inside
    ``doc.insert()``/``doc.save()``. That email renders a PDF of the document
    (BeautifulSoup + the pure-Python html5lib parser), which is pathologically
    slow — tens of seconds per document.

    The production ``Membership Application Workflow`` is active on the Member
    doctype with email alerts enabled on every state, so every test that inserts
    a Member paid this cost. Modules creating ~12 Members in setUp hung for
    13+ minutes; the whole suite was slowed and made flaky by it.

    We replace the email function with a no-op for the test process. The
    ``Workflow Action`` DocType rows are still created — that happens *before*
    the email call in ``process_workflow_actions`` — so workflow behaviour tests
    remain valid. Only the email + PDF side effect is suppressed.

    NOTE: this ``before_tests`` hook only runs for the ``integration`` test
    category. ``EnhancedTestCase`` tests are categorized ``unspecified-category``
    (because ``FrappeTestCase`` is not their *direct* base), so they never reach
    this hook — for them the same patch is applied at import time of
    ``verenigingen.tests.fixtures.enhanced_test_factory``. The patch is
    idempotent, so applying it from both places is harmless.

    Raises rather than logging on failure. A test run in which this did not take
    is not a degraded test run, it is a test run where every Member insert
    renders a PDF and can raise ``OSError: ... HostNotFoundError`` — a storm of
    unrelated failures far from this cause, which is the #291 shape exactly
    (#314).
    """
    from frappe.workflow.doctype.workflow_action import workflow_action

    def _noop_send_workflow_action_email(*args, **kwargs):
        return None

    setattr(_noop_send_workflow_action_email, _NOOP_MARKER, True)
    workflow_action.send_workflow_action_email = _noop_send_workflow_action_email

    # Assert the postcondition instead of trusting the assignment. The entire
    # purpose of this function is a side effect on another module's namespace,
    # and "it did not raise" is not evidence that the side effect took.
    if not workflow_action_emails_disabled():
        raise RuntimeError(
            "disable_workflow_action_emails() ran but "
            "workflow_action.send_workflow_action_email is not the test no-op. "
            "Every Member insert will render a PDF synchronously."
        )


def workflow_action_emails_disabled() -> bool:
    """True when the workflow-action email function is this module's no-op.

    Identified by a marker attribute rather than by object identity: the patch is
    applied from two places (this hook and the enhanced factory's import) and
    idempotency must not depend on which function object won.
    """
    from frappe.workflow.doctype.workflow_action import workflow_action

    return getattr(workflow_action.send_workflow_action_email, _NOOP_MARKER, False)


def _erpnext_before_tests_v16():
    """Create ERPNext's base test masters the v16.20 way.

    erpnext v16.20 removed ``erpnext.setup.utils.before_tests`` and replaced it
    with ``BootStrapTestData``, which is instantiated at *module import* of
    ``erpnext.tests.utils`` (a module-level ``BootStrapTestData()`` call). That
    creates the base masters once per process: Company, Territory tree, Customer
    Groups, Chart of Accounts, Fiscal Year, price lists, Modes of Payment, etc.
    Importing the module here triggers it before our tests need those masters.

    IMPORTANT: do NOT call ``setup_complete`` to create these — it duplicates the
    same records and then collides with ``BootStrapTestData``'s non-idempotent
    ``make_price_list``/``make_company`` (e.g. DuplicateEntryError on the
    "Standard Buying" Price List). ``BootStrapTestData`` must be the single
    creator. The import is cached, so triggering it from here and/or from a test
    module only runs it once.
    """
    import erpnext.tests.utils  # noqa: F401  (module-level BootStrapTestData() runs on import)

    # These helpers still exist in erpnext.setup.utils (only before_tests was
    # removed). Not guarded: this seeds the global default Company and fiscal
    # year for the whole suite, and continuing without them means every later
    # Customer / Member / Donation creation fails somewhere else with a message
    # that does not name this cause (#309, #314). If a future erpnext drops or
    # renames them, an ImportError naming them is the outcome worth having.
    from erpnext.setup.utils import enable_all_roles_and_domains, set_defaults_for_tests

    enable_all_roles_and_domains()
    set_defaults_for_tests()

    frappe.db.commit()


def before_tests():
    """
    Hook called before running tests for this app.

    Ensures ERPNext's test fixtures (Company, Item, etc.) are set up,
    since our app depends on ERPNext DocTypes.
    """
    # Suppress slow synchronous workflow-action emails (see function docstring)
    disable_workflow_action_emails()

    # Ensure ERPNext's base test masters (Company, Territory tree, Chart of
    # Accounts, Fiscal Year, Customer Groups, default roles) exist. erpnext used
    # to expose this as erpnext.setup.utils.before_tests, but v16.20 removed it,
    # so prefer that entry point for older erpnext and otherwise reimplement it
    # inline against the v16 setup wizard (see _erpnext_before_tests_v16).
    try:
        from erpnext.setup.utils import before_tests as erpnext_before_tests

        erpnext_before_tests()
    except ImportError:
        # Version dispatch, not a swallow: erpnext v16.20 removed this entry
        # point, and the ImportError branch is the one that runs on this bench
        # (measured). The generic `except Exception` that used to sit below it
        # WAS a swallow -- it hid a failure of the whole ERPNext base-master
        # bootstrap at log level INFO, and everything seeded after it assumes
        # that bootstrap succeeded.
        _erpnext_before_tests_v16()

    # Ensure all test companies exist by loading Company test records
    # ERPNext Account fixtures require: _Test Company, _Test Company 1,
    # _Test Company with perpetual inventory
    from frappe.test_runner import make_test_records

    required_companies = [
        "_Test Company",
        "_Test Company 1",
        "_Test Company with perpetual inventory",
    ]
    missing = [c for c in required_companies if not frappe.db.exists("Company", c)]

    if missing:
        # Force recreate to ensure all companies are created
        # (test record log may be stale)
        make_test_records("Company", verbose=False, force=True, commit=True)
        frappe.db.commit()

    # NOTE: the current-year Fiscal Year company-restriction fix is applied from
    # EnhancedTestCase.setUp (once per session), NOT here. before_tests runs too
    # early: frappe's before_test_setup runs make_test_records(global_test_dependencies)
    # -- including "Company", which triggers erpnext's set_defaults_for_tests and
    # RE-restricts the current FY -- AFTER this hook returns. See
    # ensure_test_fiscal_year_for_all_companies() docstring.

    # Ensure Customer test records exist (needed by Item Price and other ERPNext fixtures)
    from frappe.test_runner import make_test_records

    if not frappe.db.exists("Customer", "_Test Customer"):
        make_test_records("Customer", verbose=False, force=True, commit=True)
        frappe.db.commit()

    # #2766: committed exchange rates for every module, including those whose test
    # case has no harness setUp (plain FrappeTestCase / unittest). Idempotent.
    _create_test_exchange_rates()

    # Seed the Mode of Payment records the app and many tests depend on
    # (Bank Transfer, SEPA Direct Debit, Mollie, Manual, Cash). The same helper
    # is wired into after_migrate for production sites; CI sites are bench-new
    # without migrate, so the records are missing at test-time and
    # Member.payment_method / Donation.mode_of_payment link validation fails
    # with "Could not find Payment Method: <name>" across ~119 tests.
    from verenigingen.services.member.approval.application_helpers import (
        ensure_payment_modes_exist,
    )

    ensure_payment_modes_exist()

    # Seed Verenigingen Settings.creation_user (reqd=1) with a dedicated
    # non-Administrator test user. Required by utils.secure_operations
    # `get_system_user_for_operation`, which raises ConfigurationError when the
    # field is empty (~91 fails) and cascades MandatoryError on any later
    # .save() of the Singles doc (~71 fails). The install path normally seeds
    # this via setup/__init__.py:412 but the seed silently fails on fresh CI
    # sites; the test-side seed makes the setup deterministic.
    #
    # IMPORTANT: do NOT default to "Administrator" — PR #81 was closed for
    # silently re-enabling an Administrator fallback that secure_operations.py
    # had been hardened to refuse. We create a dedicated test user instead.
    # Use db.set_single_value to bypass the Singles .save() validation chain
    # (System Settings / Verenigingen Settings both have other reqd fields
    # that would cascade their own MandatoryError).
    _seed_verenigingen_test_system_user()

    # Reset Selling Settings.customer_group away from the root "All Customer
    # Groups" that erpnext_before_tests() sets. ERPNext's Customer controller
    # rejects any Customer Group with is_group=1 with "Cannot select a Group
    # type Customer Group" (~72 fails). Production code already uses
    # services.customer_group_resolver.resolve_non_group_customer_group() to
    # work around the bad default; this matches the resolver's behaviour for
    # tests that bypass it by writing customer.customer_group directly.
    _seed_default_leaf_customer_group()

    # Seed dummy values for MijnRood Sync Settings reqd fields (ssh_host,
    # ssh_username, db_name, db_username, db_password). The event_application
    # service tests use a StatusMappingSetupMixin that calls
    # `settings.save(ignore_permissions=True)` in setUp — and on a fresh CI
    # site where the Singles row is empty, the .save() cascades MandatoryError
    # across ~33 tests. Production sites configure these via the install/setup
    # UI; tests just need the validation to pass.
    #
    # SSH/DB credentials are never actually consumed during tests — the
    # event_application path doesn't open an SFTP connection unless a sync
    # job is triggered, which no test does. Dummy values are safe.
    _seed_mijnrood_sync_settings_dummy_credentials()

    # Seed the default Team Role master records (Team Leader, Team Member,
    # Coordinator, Secretary, Treasurer, Verenigingen Auditor) once for the whole
    # test run. Team / Team Member tests reference these by name; on a fresh CI
    # site they don't exist, so several test modules created them ad-hoc in setUp.
    # The production seeder (setup/__init__.py:create_default_team_roles) is
    # idempotent (existence-checked per role), so this is safe to run every run.
    #
    # Not guarded, for the same reason as the call in ensure_member_test_masters:
    # a missing Team Role surfaces as a link-validation failure in an unrelated
    # test, and the seeder being existence-checked means raising cannot cause a
    # spurious failure (#309, #314).
    _seed_default_team_roles()

    # A fresh CI site never runs the setup wizard, so the install defers the webhook user (#4730).
    # Modules that authenticate a webhook still expect the site to carry one.
    from verenigingen.tests.support.webhook_service_user import ensure_webhook_service_user

    ensure_webhook_service_user()

    # Last, so it sees the fully seeded site and cannot report a link that one of
    # the seeders above was about to create.
    report_stale_single_links()


def seed_for_standalone_module_runs():
    """Run ``before_tests`` the way Frappe's test runner does, for ``bench execute`` (#2361).

    The pre-queue PR job runs one ``run-tests`` per module, and the runner only runs
    ``before_tests`` for integration-category tests, so the job seeds once up front with
    ``bench --site test_site execute verenigingen.tests.setup.seed_for_standalone_module_runs``.

    ``bench execute`` does NOT set the test context the runner sets
    (``frappe.tests.utils.toggle_test_mode(True)``, called from
    ``frappe.testing.environment._initialize_test_environment``). Without it Frappe's
    password-strength policy applies, so on a fresh site erpnext's fixture users
    marcus@abc.com, thalia@abc.com and mathias@abc.com (``new_password`` "password") are
    refused with "This is a top-10 common password." ("Eastern_43A1W" passes.) Locally the users already existed, which hid it. Call this, not
    ``before_tests``, from any non-runner entry point.

    It also mutes outgoing mail for the call. With ``in_test`` on, a new User's welcome
    email is sent synchronously from the ``after_commit`` queue, and a fresh site has no
    outgoing Email Account ("Email Account not setup"), which re-enters ``commit`` and
    fails the seed. Nothing here needs a mail to leave; the Email Queue rows still insert.
    """
    from frappe.tests.utils import toggle_test_mode

    was_in_test = bool(frappe.in_test)
    was_muted = frappe.flags.mute_emails
    toggle_test_mode(True)
    frappe.flags.mute_emails = True
    try:
        before_tests()
    finally:
        toggle_test_mode(was_in_test)
        frappe.flags.mute_emails = was_muted


def _create_test_exchange_rates():
    """Seed stored Currency Exchange rows and COMMIT them (#2766).

    Committed so the class-level rollback of a plain FrappeTestCase module cannot
    take them away. A `_create_*` builder, like the other seed helpers here.
    """
    from verenigingen.tests.fixtures.enhanced_test_factory import ensure_test_exchange_rates

    ensure_test_exchange_rates()
    frappe.db.commit()


def find_stale_single_links():
    """Return this app's Single doctype Link fields whose target no longer exists.

    A Single's values live in `tabSingles` and are never rolled back, so one bad
    write outlives every test and every run. Nothing validates them in the
    meantime: the harness configures Singles with `frappe.db.set_value(...)`,
    which writes straight to the table and skips the document validation chain.
    The rot therefore stays invisible until some unrelated code path does a real
    `settings.save()` -- at which point Frappe validates EVERY link field at once
    and throws naming all of them together, in whatever test happened to trigger
    the save.

    That is how `test_site_5` came to fail 19/19 in setUp with a single
    LinkValidationError naming three fields, on develop as much as on any branch.
    The tests were fine; the site was stale. Read as a code failure, it cost a
    wrong diagnosis before the control run showed develop failing identically.

    Returns a list of dicts: doctype, fieldname, target_doctype, value.
    """
    problems = []
    for doctype in _app_single_doctypes():
        for df in frappe.get_meta(doctype).get_link_fields():
            target_doctype = df.options
            # Skip Dynamic Link-ish rows and links to doctypes an optional app owns.
            if not target_doctype or not frappe.db.exists("DocType", target_doctype):
                continue
            value = frappe.db.get_single_value(doctype, df.fieldname)
            if not value:
                continue
            if not frappe.db.exists(target_doctype, value):
                problems.append(
                    {
                        "doctype": doctype,
                        "fieldname": df.fieldname,
                        "target_doctype": target_doctype,
                        "value": value,
                    }
                )
    return problems


def _app_single_doctypes():
    """Single doctypes owned by this app, resolved through their Module Def."""
    singles = frappe.get_all("DocType", filters={"issingle": 1}, fields=["name", "module"])
    return sorted(
        d.name for d in singles if frappe.db.get_value("Module Def", d.module, "app_name") == "verenigingen"
    )


def report_stale_single_links():
    """Print any stale Single links found, prominently. Deliberately does NOT raise.

    Raising was the first instinct and is wrong here, on measured grounds: two of
    the five local test sites already carry a dangling link in a Single this app
    owns (`Verenigingen Payments Settings.webhook_user` on one, `E-Boekhouden
    Settings.default_company` on another), and neither prevents its site from
    running. A guard that threw would have reddened both immediately, and CI's
    state is unmeasured -- a false throw here fails all twelve shards at bootstrap.

    The defect being addressed is misattribution, not the stale value itself. A
    named list at the top of the run turns "19 identical errors, cause unknown"
    into one line naming the site's actual problem. Promote to a raise only with
    evidence from a real CI run that the healthy state is genuinely empty.

    `print` rather than `frappe.logger()`: bare loggers default to level ERROR
    under `bench run-tests`, so a `.warning()` here would write nothing at all.
    The harness captures stdout.
    """
    problems = find_stale_single_links()
    if not problems:
        return problems

    print("=" * 78)
    print(f"STALE SINGLE LINKS on site '{frappe.local.site}' -- {len(problems)} found")
    print("These point at records that do not exist. They are NOT caused by your")
    print("branch. Any code path that does a real .save() on one of these Singles")
    print("will throw LinkValidationError naming every bad field at once, in")
    print("whatever unrelated test triggers the save.")
    for p in problems:
        print(f"  {p['doctype']}.{p['fieldname']} -> {p['target_doctype']} '{p['value']}' MISSING")
    print("Fix the site (clear or repoint the field); do not chase the test.")
    print("=" * 78)
    return problems


def ensure_member_test_masters():
    """Idempotently seed the master records member-domain tests depend on.

    The app's ``before_tests`` hook seeds these for a full suite run, but it is
    UNRELIABLE for single-module runs in the current erpnext-v16 setup (its
    bootstrap raises an uncaught error), so any module run in ISOLATION must
    seed its own masters. This helper bundles the individual idempotent seeders
    so a test module only needs one call in ``setUpClass``.

    Seeds:
    - Verenigingen Settings.creation_user (a real, enabled non-Administrator
      system user) — required by ``utils.secure_operations`` for the
      customer<->donor link, application submission, etc.
    - Payment modes (Bank Transfer, SEPA Direct Debit, ...) — Member.payment_method
      and Donation.mode_of_payment link validation.
    - Default Team Role masters.

    Every called seeder is existence-checked / idempotent, so this is safe to
    call from every module's ``setUpClass`` (it short-circuits when masters are
    already present).
    """
    # ERPNext base masters (Company, Territory tree, Customer Groups, ...) must
    # exist before any of the seeders/tests below that create Customers, Members
    # or Donations — otherwise customer creation fails with
    # "Could not find Territory: All Territories".
    ensure_erpnext_base_masters()

    _seed_verenigingen_test_system_user()

    from verenigingen.services.member.approval.application_helpers import (
        ensure_payment_modes_exist,
    )

    ensure_payment_modes_exist()

    # A leaf Customer Group WITH a default selling Price List is required for the
    # membership-application invoice path (Sales Invoice.selling_price_list is a
    # reqd field resolved from the Customer Group). Without this, isolated module
    # runs fail invoice creation. Idempotent / existence-checked internally.
    _seed_default_leaf_customer_group()

    # Not guarded. Team Role is hardcoded-by-name master data that tests resolve
    # by that name; a missing one surfaces as a link-validation failure in an
    # unrelated test rather than here. The seeder is existence-checked and
    # idempotent, so raising cannot cause a spurious failure (#309, #314).
    _seed_default_team_roles()


def _erpnext_base_masters_present():
    """Has ``BootStrapTestData()`` seeded ERPNext's base masters on this site?

    Deliberately NOT ``exists("Territory", "All Territories")`` alone. That row
    used to be a sound proxy for the whole set -- ``get_preset_records("India")``
    creates "All Territories", "All Customer Groups", "All Item Groups",
    "All Supplier Groups" and ``Warehouse Type`` "Transit" in one batch
    (``erpnext/setup/setup_wizard/operations/install_fixtures.py``), so any one
    of them implied the batch had run.

    ``ensure_root_territory`` broke that: it creates the root on its own, from
    three call sites that never reach this function
    (``tests/utils/base.py`` -> ``VereningingenTestCase.setUpClass``, and
    ``enhanced_test_factory`` twice per ``setUp``). A class on either harness base
    running first therefore satisfies a root-only gate, and the 30+ modules that
    call ``ensure_member_test_masters()`` from ``setUpClass`` afterwards would
    early-return here and seed NOTHING -- no Customer Groups, no Chart of
    Accounts, no Modes of Payment, no ``set_defaults_for_tests()``.

    That was impossible before ``ensure_root_territory`` existed, because
    ``ensure_netherlands_territory`` linked "Netherlands" to a parent it did not
    create, so a missing root RAISED (#516) rather than being quietly filled in.
    Fixing the raise is what made the sentinel forgeable, which is why the gate
    moves here in the same change.

    The second conjunct used to be ``Supplier Group`` "All Supplier Groups" --
    "the half that cannot be forged", per this docstring before #562 -- on the
    strength of this app writing no ``Supplier Group`` anywhere. #562 broke THAT
    invariant too: ``ensure_root_supplier_group()`` now creates exactly that row
    from both harness bases, the same shape that made the Territory-only gate
    forgeable in the first place (MEASURED: with only the Territory root seeded,
    the old two-doctype gate read closed). ``Warehouse Type`` "Transit" replaces
    it as the sentinel this app genuinely never writes (0 occurrences outside
    comments, verified) -- Company creation depends on it
    (``create_default_warehouses`` -> "Could not find Warehouse Type: Transit"),
    so nothing here can create a plausible reason to write it defensively either.
    The root Territory is kept in the conjunction because it is the row every
    Customer defaults to, so its absence must open the gate even on a site that
    somehow has the rest.

    Caveat on "genuinely never writes": that holds for how CI actually
    provisions a site (``reinstall`` + ``install-app``, which marks patches
    complete without executing them -- ``set_all_patches_as_completed()``).
    erpnext's ``v13_0/stock_entry_enhancements`` patch creates this exact row
    directly, outside ``get_preset_records``, when it actually RUNS -- which
    would only happen on a site restored from a pre-that-patch snapshot and
    then migrated forward. If this app ever provisions test sites that way,
    this sentinel silently stops detecting an unseeded site.

    Residual, deliberately NOT handled here: ``BootStrapTestData()`` runs on
    IMPORT, once per process. If a rollback removes its rows after that import,
    re-entering the branch below cannot recreate them -- the import is cached and
    a no-op. That predates this change and is unchanged by it; the gate opening is
    still strictly better than closing on a row a neighbour forged.
    """
    return frappe.db.exists("Territory", "All Territories") and frappe.db.exists(
        "Warehouse Type", "Transit"
    )


def ensure_erpnext_base_masters():
    """Idempotently ensure ERPNext's base test masters exist for isolated runs.

    The ``before_tests`` hook seeds the ERPNext base masters (Company, the
    Territory tree incl. "All Territories", Customer Groups, Chart of Accounts,
    Modes of Payment, ...) via ``_erpnext_before_tests_v16`` for full-suite runs.
    A single-module ``run-tests --module`` run does NOT execute ``before_tests``,
    so on a fresh/snapshot site those masters are absent and any Customer/Member/
    Donation creation fails with "Could not find Territory: All Territories".

    Importing ``erpnext.tests.utils`` runs its module-level ``BootStrapTestData()``
    once per process (the import is cached), which creates all of the above. We
    only trigger it when those masters are missing, so this is a cheap no-op once
    seeded -- see ``_erpnext_base_masters_present`` for why the check is not the
    root Territory alone.
    """
    if _erpnext_base_masters_present():
        ensure_netherlands_territory()
        return

    import erpnext.tests.utils  # noqa: F401  (module-level BootStrapTestData() runs on import)

    # set_defaults_for_tests wires the global default Company / fiscal year etc.
    #
    # Not guarded. This runs only on the branch where the Territory tree was
    # absent, i.e. a site with no ERPNext base masters at all; continuing past a
    # failure here leaves the global defaults unset and every later Customer /
    # Member / Donation creation fails somewhere else with a message that does
    # not name this cause (#309, #314). If a future erpnext drops or renames
    # these, an ImportError naming them is the outcome worth having.
    from erpnext.setup.utils import enable_all_roles_and_domains, set_defaults_for_tests

    enable_all_roles_and_domains()
    set_defaults_for_tests()

    frappe.db.commit()

    # set_defaults_for_tests restricts the current-year Fiscal Year to the default
    # company; undo that here too so --module self-seeding matches before_tests.
    ensure_test_fiscal_year_for_all_companies()

    ensure_netherlands_territory()


def _insert_tree_root(doctype, name_field, root_name):
    """Insert a tree ROOT that is really parentless (#4675).

    erpnext's Territory / Customer Group / Supplier Group ``validate()`` runs
    ``set_root_as_default_parent``: an empty parent becomes ``get_root_of(doctype)``
    unless that is the doc itself. With the root absent but its children still
    present (a savepoint probe's raw DELETE, or a rolled-back root), ``get_root_of``
    returns whichever top-level survivor the query yields first -- on a CI-shaped
    site ``India`` / ``Donors``, both LEAVES -- so the "root" was inserted as a child
    of a leaf. frappe's newer ``validate_nsm_parent`` refuses that ("... must be a
    group node"); older frappe accepts it silently and leaves a tree with no root.

    ``ignore_validate`` skips only the controller ``validate()`` (the defaulting);
    the field/mandatory checks still run. When other rows survive, their lft/rgt
    no longer nest inside the new root, so the tree is rebuilt from the
    ``parent_*`` fields, which a raw DELETE leaves intact (a no-op rebuild on an
    empty tree).
    """
    from frappe.utils.nestedset import rebuild_tree

    root = frappe.get_doc({"doctype": doctype, name_field: root_name, "is_group": 1})
    root.flags.ignore_validate = True
    root.insert(ignore_permissions=True)
    rebuild_tree(doctype)


def ensure_root_territory():
    """Guarantee the root ``All Territories`` exists, named exactly that. Idempotent.

    A fresh ``bench --site <site> reinstall`` leaves ``tabTerritory`` EMPTY, and
    neither snapshot image carries a single Territory row (both measured in #516).
    The tree comes from erpnext's ``BootStrapTestData()``, which this app reaches
    two ways: ``ensure_erpnext_base_masters()`` above, i.e. only from the modules
    that call ``ensure_member_test_masters()``; or as an import side effect of
    ``enhanced_test_factory``, which is wrapped in a bare ``except Exception:
    pass``. Either way it is a neighbour's doing, and CI shard bins re-pack on
    measured runtime, so nothing makes that neighbour run first (#516).

    Same shape as ``ensure_root_department`` below: hardcoded name,
    ``db.exists``-gated, untracked, and shared with production Customer/Supplier
    records, so per-test drains must not delete it (#309).

    Deliberately does NOT commit. Both harness bases call this from setup that
    runs BEFORE the captured-insert hook is installed (``EnhancedTestCase.setUp``
    installs it at the end, ``VereningingenTestCase`` has no such hook), so the
    row is never claimed by a drain; a commit here would instead make every
    uncommitted row a caller had already created durable.
    """
    if frappe.db.exists("Territory", "All Territories"):
        return

    _insert_tree_root("Territory", "territory_name", "All Territories")

    # "It did not raise" is not evidence the row landed under the name every
    # caller hardcodes -- that is exactly how the company-suffixed
    # "All Departments - _TC" went unnoticed (see ensure_root_department).
    if not frappe.db.exists("Territory", "All Territories"):
        raise RuntimeError(
            "Root Territory 'All Territories' still does not exist after creating it; "
            "every Customer creation and every child Territory insert will fail."
        )


def ensure_netherlands_territory():
    """Guarantee the "Netherlands" Territory exists. Idempotent.

    Nothing else creates it. ERPNext's country Territory comes from the setup
    wizard, and the only ``before_tests`` hook on this bench is hrms's, which calls
    ``setup_complete()`` with ``country="India"`` -- so a fresh site gets the
    *India* territory (this is also where the site's Asia/Kolkata timezone comes
    from). Meanwhile fixtures across this app hardcode ``territory="Netherlands"``.

    It used to be created only inside ``EnhancedTestDataFactory._ensure_master_data``,
    behind two nested swallows that logged to a file rather than stdout. When a
    shard reshuffle moved a test that builds a Customer to position 1 of its shard,
    the missing territory surfaced as ``LinkValidationError: Could not find
    Territory: Netherlands`` in a test that had nothing to do with the change that
    triggered it (#291). Owning it here means both harnesses get it -- the factory
    covers the 780 EnhancedTestCase files, but the 289 VereningingenTestCase files
    never called it.

    Deliberately NOT tracked for cleanup: a country-level Territory is shared with
    production Customer/Supplier records, so per-test drains must not delete it.
    """
    # BEFORE the "Netherlands" early return, not after it: the root is what the
    # rest of the suite needs (every Customer defaults to it), and a site can
    # have "Netherlands" without it -- at which point returning early leaves the
    # root missing for everyone. The cost is an existence check on a path that
    # already does one -- deliberately not stated as a per-setUp count, because
    # the number depends on the base: `VereningingenTestCase` reaches this from
    # setUpClass, while the `EnhancedTestCase` chain reaches it twice per setUp
    # (`enhanced_test_factory` `_ensure_production_ready_setup` and again inside
    # `_ensure_master_data`, which carries no once-flag).
    #
    # This call site is where #516 surfaced:
    # `VereningingenTestCase.setUpClass` -> here -> "Could not find Parent
    # Territory: All Territories", killing the whole class in setUpClass on any
    # site where no earlier module had built the tree. Seeding the root here is
    # what makes both harness bases independent of module order; a guard in the
    # module that reported it could not have helped, because the raise happens
    # inside `super().setUpClass()` before any module code runs.
    ensure_root_territory()

    if frappe.db.exists("Territory", "Netherlands"):
        return

    frappe.get_doc(
        {
            "doctype": "Territory",
            "territory_name": "Netherlands",
            "parent_territory": "All Territories",
        }
    ).insert(ignore_permissions=True)


def ensure_root_department():
    """Guarantee the root ``All Departments`` exists, named exactly that. Idempotent.

    ``Chapter.after_insert()`` calls ``_sync_department()``, which parents its
    department under the hardcoded name ``All Departments``. Same shape as the
    Territory above: hardcoded name, ``db.exists``-gated, untracked, and shared
    with production data, so per-test drains must not delete it (#309).

    It must be created WITHOUT a company. ``Department.autoname`` reads::

        if self.company:
            self.name = get_abbreviated_name(self.department_name, self.company)
        else:
            self.name = self.department_name

    so passing a company yields ``All Departments - _TC``, which satisfies nobody:
    not the ``db.exists("Department", "All Departments")`` guard that precedes the
    insert, and not ``_sync_department``'s parent lookup. The factory's version did
    pass a company, so on any site where its branch actually fired it created the
    wrong record and then re-created it on every subsequent call. Nobody saw that,
    because the whole block sat behind a swallow whose warning went nowhere.
    ERPNext's own ``create_default_departments`` omits company on this record for
    the same reason; ``company`` is ``reqd``, hence ``ignore_mandatory``.
    """
    if frappe.db.exists("Department", "All Departments"):
        return

    frappe.get_doc(
        {
            "doctype": "Department",
            "department_name": "All Departments",
            "is_group": 1,
            "parent_department": "",
        }
    ).insert(ignore_permissions=True, ignore_mandatory=True)

    # "It did not raise" is not evidence the record landed under the name every
    # caller hardcodes -- that is exactly how the company-suffixed version went
    # unnoticed.
    if not frappe.db.exists("Department", "All Departments"):
        raise RuntimeError(
            "Root Department 'All Departments' still does not exist after creating it; "
            "Chapter.after_insert() -> _sync_department() will fail for every chapter."
        )


def ensure_root_item_group():
    """Guarantee the root ``All Item Groups`` exists, named exactly that. Idempotent.

    Same gap as ``ensure_root_territory`` above, for a different root (#562).
    ``erpnext.tests.utils.BootStrapTestData()`` creates it in the same batch as
    "All Territories" and "All Customer Groups" (``get_preset_records("India")``
    -- see ``_erpnext_base_masters_present``'s docstring), but that batch only
    runs from ``ensure_erpnext_base_masters()``, which neither harness base
    calls directly: both call ``ensure_netherlands_territory()`` (hence
    ``ensure_root_territory`` existing at all), never
    ``ensure_erpnext_base_masters()`` itself. So a fresh site whose first test
    is harness-based got the Territory root and NOT this one -- MEASURED:
    deleting both trees and calling ``ensure_prerequisites()`` (which happens
    to self-heal "All Customer Groups") left "All Item Groups" absent, and
    ``tests/backend/components/test_membership_utilities.py``'s
    ``_create_membership_item`` -- used by every ``EnhancedTestCase`` that calls
    ``MembershipTestUtilities.create_membership_type_with_dues_schedule`` with
    the default ``create_item=True`` -- raised ``LinkValidationError: Could not
    find Parent Item Group: All Item Groups``.

    Same shape as ``ensure_root_territory``: hardcoded name, ``db.exists``-gated,
    untracked (shared with production Item records, so per-test drains must not
    delete it), and deliberately does NOT commit -- both harness bases call this
    from setup that runs before the captured-insert hook is installed.

    Residual, shared with ``ensure_root_territory``/``ensure_root_department``
    and not newly introduced here: ERPNext's own preset creates this row as
    ``_("All Item Groups")``, so on a non-English site language this and the
    real one would coexist and ``NestedSet.validate_one_root`` would raise
    ``NestedSetMultipleRootsError``. This app hardcodes English test data
    throughout; not fixed here.
    """
    if frappe.db.exists("Item Group", "All Item Groups"):
        return

    frappe.get_doc(
        {"doctype": "Item Group", "item_group_name": "All Item Groups", "is_group": 1}
    ).insert(ignore_permissions=True)

    if not frappe.db.exists("Item Group", "All Item Groups"):
        raise RuntimeError(
            "Root Item Group 'All Item Groups' still does not exist after creating it; "
            "every child Item Group insert and every Item.item_group='All Item Groups' "
            "assignment will fail."
        )


def ensure_root_customer_group():
    """Guarantee the root ``All Customer Groups`` exists, named exactly that.

    Same reasoning as ``ensure_root_item_group`` above, for the Customer Group
    tree (#562). Idempotent, untracked, does not commit -- see that function's
    docstring for why.
    """
    if frappe.db.exists("Customer Group", "All Customer Groups"):
        return

    _insert_tree_root("Customer Group", "customer_group_name", "All Customer Groups")

    if not frappe.db.exists("Customer Group", "All Customer Groups"):
        raise RuntimeError(
            "Root Customer Group 'All Customer Groups' still does not exist after "
            "creating it; every Customer creation that defaults to it will fail."
        )


def ensure_root_supplier_group():
    """Guarantee the root ``All Supplier Groups`` exists, named exactly that.

    Same reasoning as ``ensure_root_item_group`` above, for the Supplier Group
    tree (#562). Idempotent, untracked, does not commit -- see that function's
    docstring for why.
    """
    if frappe.db.exists("Supplier Group", "All Supplier Groups"):
        return

    _insert_tree_root("Supplier Group", "supplier_group_name", "All Supplier Groups")

    if not frappe.db.exists("Supplier Group", "All Supplier Groups"):
        raise RuntimeError(
            "Root Supplier Group 'All Supplier Groups' still does not exist after "
            "creating it; every Supplier creation that defaults to it will fail."
        )


def _is_company_scoped_fixture_fy(fy_name, companies):
    """True for a row ``ensure_company_scoped_fiscal_year`` owns: ``FY-<company>-<year>``
    listing that company (#3898). Matching on the listed company, not on a bare ``FY-``
    prefix, because the shared ``FY-<year>`` rows carry the same prefix and must still be
    unrestricted."""
    return any(fy_name.startswith(f"FY-{company}-") for company in companies)


def ensure_unrestricted_fiscal_year(target_date, company):
    """Return ``(fy_name, cleared)``: a Fiscal Year covering ``target_date`` for EVERY company.

    ``ensure_fiscal_year_exists`` (production, e-Boekhouden) takes the first covering row
    with ``LIMIT 1`` and no ORDER BY, and appends ``company`` to it when it is restricted.
    Stripping whatever it returned therefore also un-restricted #3898's company-scoped
    ``FY-<company>-<year>`` rows (#4289). So this picks the row itself: an unrestricted
    one, else a restricted non-fixture one (CI's erpnext may restrict the current year to
    ``_Test Company``; inherited claim, unverified), and never a scoped fixture row. The production helper is called
    only when nothing covers the date, and the production ordering is left alone.
    """
    from frappe.utils import getdate

    from verenigingen.e_boekhouden.utils.consolidated.date_utils import (
        ensure_fiscal_year_exists,
    )

    # Lazy: the factory imports this module at import time.
    from verenigingen.tests.fixtures.enhanced_test_factory import suspend_insert_capture

    target_date = getdate(target_date)
    covering = frappe.db.sql_list(
        """SELECT name FROM `tabFiscal Year`
        WHERE %s BETWEEN year_start_date AND year_end_date AND disabled = 0
        ORDER BY name""",
        (target_date,),
    )
    rows = {
        name: frappe.get_all("Fiscal Year Company", filters={"parent": name}, pluck="company")
        for name in covering
    }
    candidates = [n for n in covering if not _is_company_scoped_fixture_fy(n, rows[n])]
    if candidates:
        # Prefer a row that is already unrestricted: nothing to strip.
        fy_name = min(candidates, key=lambda n: (bool(rows[n]), n))
    elif covering:
        # Only scoped fixture rows cover the date. Production would hand one back and
        # append `company` to it; add an unrestricted row beside them instead (the
        # overlap check only rejects two rows that list the SAME company).
        # Shared, session-wide master data built lazily from inside a test body: keep the
        # captured-insert drain from deleting it at that test's teardown (#4289, same
        # class as #3898/#4076), or every later class in the shard loses its FY.
        with suspend_insert_capture():
            fy_name = str(target_date.year)
            if frappe.db.exists("Fiscal Year", fy_name):
                fy_name = f"{fy_name}-unrestricted"
            fy = frappe.get_doc(
                {
                    "doctype": "Fiscal Year",
                    "year": fy_name,
                    "year_start_date": f"{target_date.year}-01-01",
                    "year_end_date": f"{target_date.year}-12-31",
                }
            )
            fy.insert(ignore_permissions=True)
    else:
        with suspend_insert_capture():
            fy_name = ensure_fiscal_year_exists(target_date, company)

    listed = frappe.get_all("Fiscal Year Company", filters={"parent": fy_name}, pluck="company")
    cleared = 0
    if listed and not _is_company_scoped_fixture_fy(fy_name, listed):
        cleared = len(listed)
        frappe.db.delete("Fiscal Year Company", {"parent": fy_name})
    return fy_name, cleared


def unrestrict_current_fiscal_years(target_date=None):
    """Drop the company restriction on every Fiscal Year covering ``target_date`` (default
    today), EXCEPT #3898's ``FY-<company>-<year>`` scoped fixture rows (#4289: four test
    helpers looped over every covering row and un-scoped those too). Does not commit.
    Returns the names it unrestricted."""
    from frappe.utils import getdate, today

    covering = frappe.db.sql_list(
        """SELECT name FROM `tabFiscal Year`
        WHERE %s BETWEEN year_start_date AND year_end_date AND disabled = 0""",
        (getdate(target_date or today()),),
    )
    cleared = []
    for fy_name in covering:
        listed = frappe.get_all("Fiscal Year Company", filters={"parent": fy_name}, pluck="company")
        if listed and not _is_company_scoped_fixture_fy(fy_name, listed):
            frappe.db.delete("Fiscal Year Company", {"parent": fy_name})
            cleared.append(fy_name)
    return cleared


def ensure_test_fiscal_year_for_all_companies():
    """Guarantee a Fiscal Year covers today() and applies to EVERY company.

    Two date-driven failure modes this prevents -- both recur every new calendar
    year, which is why there is deliberately NO hardcoded year here:

    1. Company-restricted current FY. erpnext's ``set_defaults_for_tests`` links
       the current calendar year's Fiscal Year to the default company
       (``_Test Company``) via the FY ``companies`` child table, which RESTRICTS
       the FY to that one company. Any test that posts a dated document against a
       different company (e.g. ``_Test Company 2``) then fails with
       "Date <today> is not in any active Fiscal Year for <company>". Clearing the
       child table makes the FY apply to all companies (erpnext treats an empty
       ``companies`` table as "all companies").
    2. Missing FY. On a fresh site, or once the wall clock passes the bootstrap's
       pre-seeded range, no Fiscal Year covers today(). The production helper
       ``ensure_fiscal_year_exists`` creates the calendar-year FY for today().

    Idempotent and date-driven, so it self-heals every January with zero edits --
    no recurrence in 2027 and beyond.
    """
    # Unguarded deliberately. The swallow here was worse than a silent skip: the
    # un-restriction below and its commit ran ONLY on the success path, so a
    # failure part-way through left a company-RESTRICTED Fiscal Year in place --
    # strictly worse than no FY at all, and the exact trap documented at
    # `tests/setup/__init__.py` for the re-restriction cascade. Failing here says
    # so; logging produced an order-dependent "Posting Date ... not in any active
    # Fiscal Year" across whole shards instead (#309).
    from frappe.utils import today

    company = frappe.defaults.get_global_default("company") or frappe.db.get_value("Company", {}, "name")
    fy_name, cleared = ensure_unrestricted_fiscal_year(today(), company)
    frappe.db.commit()
    logger.info(
        f"ensure_test_fiscal_year_for_all_companies: fy={fy_name} cleared_company_restrictions={cleared}"
    )


def ensure_default_company():
    """Guarantee a global default Company is set for the test session.

    Several code paths rely on the framework default company being set:
    - the Opportunity ``company`` field's ``:Company`` default (mandatory on
      erpnext v16 -- an empty default raises MandatoryError, breaking CRM
      opportunity creation from contact requests);
    - Mollie payment-gateway cash-account resolution ("No cash account found for
      company ''").

    On a fresh CI site erpnext's ``set_defaults_for_tests`` does not reliably
    leave a global default company set, so those paths get an empty company.
    Production sites always have one; set it here for parity. Idempotent.
    """
    if frappe.defaults.get_global_default("company"):
        return
    company = frappe.db.get_value("Company", "_Test Company", "name") or frappe.db.get_value(
        "Company", {}, "name"
    )
    if not company:
        return
    frappe.db.set_single_value("Global Defaults", "default_company", company)
    frappe.db.set_default("company", company)
    frappe.db.commit()
    logger.info(f"ensure_default_company: set global default company={company}")


def _grant_test_user_admin_role(user_email):
    """Idempotently give `user_email` a direct Verenigingen Administrator Has Role row."""
    filters = {"parent": user_email, "parenttype": "User", "role": "Verenigingen Administrator"}
    if frappe.db.exists("Has Role", filters):
        return
    frappe.get_doc(
        {
            "doctype": "Has Role",
            "parent": user_email,
            "parenttype": "User",
            "parentfield": "roles",
            "role": "Verenigingen Administrator",
        }
    ).insert(ignore_permissions=True)
    frappe.clear_cache(user=user_email)


def restore_harness_system_user():
    """Put the harness system user back after a test ran the full ``sync_fixtures``.

    The fixture sync imports role_profile.json / user.json; the User saves REPLACE the system user's
    direct roles with its profile's and drop ``Verenigingen Administrator`` (the only role that can
    create a Donation), so every later public-donation insert in the shard raises PermissionError
    (#4434 merge-group red). Register it with ``cls.addClassCleanup`` BEFORE the sync.
    """
    _seed_verenigingen_test_system_user()
    frappe.clear_cache(user="verenigingen-test-system@example.invalid")


def _seed_verenigingen_test_system_user():
    """Create a test system user and wire it into Verenigingen Settings.

    The user is enabled and uses a non-routable email domain so any test
    email leak is harmless.

    It must NOT hold System Manager (#3544): Verenigingen Settings refuses a
    System Manager as ``creation_user`` (a human admin must never be named as
    the locked service account), and ``get_system_user_for_operation`` only
    gates on user-exists + enabled, so nothing needs the role. The role is
    also stripped from a reused user, and the role PROFILE chosen below must
    not carry it either (the ``Verenigingen Administrator`` profile does).

    Roles: ``Verenigingen Staff`` — grants Customer create/write, which
    ``Member.after_insert`` -> ``create_customer_for_member`` needs when an
    application is submitted as this user (without it, submit_application fails
    with "Insufficient permissions to create Customer" and the whole
    membership-application test cohort errors).

    ``Verenigingen Staff`` is a custom-fixture role loaded by ``bench migrate`` /
    ``bench import-fixtures``, which do NOT run on fresh CI sites created via
    ``bench new-site``. Appending a non-existent role link would make
    ``user.insert()`` throw, so it is added only when the Role actually exists.
    ``Verenigingen Administrator`` is likewise a fixture role, so it is granted only
    when the Role exists (see the profile step below).
    """
    test_user_email = "verenigingen-test-system@example.invalid"
    desired_roles = []
    if frappe.db.exists("Role", "Verenigingen Staff"):
        desired_roles.append("Verenigingen Staff")

    if not frappe.db.exists("User", test_user_email):
        user = frappe.new_doc("User")
        user.email = test_user_email
        user.first_name = "Verenigingen"
        user.last_name = "Test System"
        user.enabled = 1
        user.user_type = "System User"
        user.send_welcome_email = 0
        for role in desired_roles:
            user.append("roles", {"role": role})
        user.insert(ignore_permissions=True)
        frappe.db.commit()
    else:
        # Roles aren't re-applied to an already-existing (reused) user above, so
        # ensure the desired roles are present.
        user = frappe.get_doc("User", test_user_email)
        existing_roles = {r.role for r in user.roles}
        missing = [r for r in desired_roles if r not in existing_roles]
        if missing or "System Manager" in existing_roles:
            # A reused user may still carry System Manager from before #3544.
            user.set("roles", [r for r in user.roles if r.role != "System Manager"])
            for role in missing:
                user.append("roles", {"role": role})
            user.save(ignore_permissions=True)
            frappe.db.commit()

    # After the audit #2 Rule-5 cap, HIGH/CRITICAL API access is grantable ONLY
    # through an assigned role PROFILE -- a bare role (even System Manager) tops out
    # at MEDIUM. The creation_user drives automated privileged operations that call
    # decorated endpoints in-process (e.g. create_volunteer_from_member
    # @high_security_api during application approval, assign_member_to_chapter
    # @critical_api during chapter assignment), so it must carry a profile granting
    # those tiers or those operations fail closed. Assign the highest-tier profile
    # that exists as a fixture on this site (guarded like the roles above; a
    # non-existent profile -- or its synced roles -- would make save() throw on a
    # bare CI site).
    #
    # "Verenigingen Administrator" is NOT a candidate: its profile includes System
    # Manager, which the creation_user may not hold (#3544). Treasurer is a CRITICAL-tier
    # profile without it that also carries the accounting rights (Sales Invoice, Journal
    # Entry, Payment Entry, Cost Center) the secure_document_operation escalations need.
    for profile_name in ("Verenigingen Treasurer", "Verenigingen Staff"):
        if not frappe.db.exists("Role Profile", profile_name):
            continue
        user = frappe.get_doc("User", test_user_email)
        assigned = {rp.role_profile for rp in (user.get("role_profiles") or [])}
        # The profile sync REPLACES direct roles on every User save, and the profile no
        # longer brings "Verenigingen Administrator" (it came with the Administrator
        # profile before #3544). The application cohort needs that role: only it (and
        # System Manager) may read Volunteer Interest Category, so without it adding
        # ticked interest areas as this user fails with an empty PermissionError.
        # The grant must FOLLOW this seed's own profile save below: a user seeded by develop
        # holds the role until that save strips it. It is a Has Role row; idempotent.
        admin_role_exists = frappe.db.exists("Role", "Verenigingen Administrator")
        admin_role_missing = admin_role_exists and not frappe.db.exists(
            "Has Role",
            {"parent": test_user_email, "parenttype": "User", "role": "Verenigingen Administrator"},
        )
        if profile_name not in assigned or admin_role_missing:
            if profile_name not in assigned:
                user.set("role_profiles", [{"role_profile": profile_name}])
                user.role_profile_name = profile_name
                user.save(ignore_permissions=True)
            if admin_role_exists:
                _grant_test_user_admin_role(test_user_email)
            frappe.db.commit()
            try:
                from verenigingen.utils.security.api_security_framework import get_security_framework

                get_security_framework().auth_engine.invalidate_user_cache(test_user_email)
            except Exception as cache_error:
                # Genuinely best-effort: the cache TTL bounds how long a stale
                # entry can last. Logged rather than silent, so a systematic
                # failure here is at least visible (#309).
                logger.warning(f"Security cache invalidation failed: {cache_error}")
        break

    current = frappe.db.get_single_value("Verenigingen Settings", "creation_user")
    if current != test_user_email:
        # set_single_value writes the Singles row directly without firing
        # validate (which would trip on other reqd fields on a fresh site).
        frappe.db.set_single_value("Verenigingen Settings", "creation_user", test_user_email)
        frappe.db.commit()

        # "It did not raise" is not evidence the write took. `set_single_value`
        # writes the Singles row directly, and an empty `creation_user` makes
        # `get_system_user_for_operation` raise ConfigurationError (~91 tests)
        # and cascades MandatoryError on any later `.save()` of the Single
        # (~71 more) -- none of which name this seeding step (#309).
        if frappe.db.get_single_value("Verenigingen Settings", "creation_user") != test_user_email:
            raise RuntimeError(
                "Verenigingen Settings.creation_user did not take after seeding; "
                "get_system_user_for_operation will raise ConfigurationError in every "
                "test that reaches it."
            )

    # Seed Verenigingen Settings.company. The membership-application invoice path
    # (services/member/approval/application_payments.create_membership_invoice_with_amount)
    # stamps Sales Invoice.company from this Single; on a fresh/snapshot site it
    # is empty, so the invoice insert fails and approval returns invoice=None.
    # Full-suite/production runs configure this via setup; an isolated --module
    # run does not, so seed it here. Prefer a EUR company (SEPA/currency-clean):
    # `_seed_default_leaf_customer_group` below reads this company's currency to
    # pick a matching selling Price List, and the membership invoice is stamped
    # with this company, so a non-EUR pick needs a conversion rate.
    #
    # Self-heal a STALE value too (not just an empty one): a co-located test can
    # delete the company this Single points at, after which the chapter
    # cost-center resolver's frappe.db.exists() check fails and it falls through
    # to the ambiguous "Multiple active companies found" branch and returns None
    # (with ERPNext's 20 test companies present, the single-company shortcut never
    # fires). Re-seed whenever the configured company is missing or gone.
    #
    # NB: deliberately do NOT also seed Global Defaults.default_company. The
    # resolver's FIRST source (Verenigingen Settings.company) is enough, and
    # seeding the framework-wide default company has side effects on unrelated
    # code that reads it -- e.g.
    # services.volunteer.volunteer_expense_setup.get_organization_cost_center,
    # which then takes its create-cost-center branch and flips tests that assert
    # "no default company configured" into a different (and currently buggy)
    # path. Keep the heal scoped to the field the chapter resolver prefers.
    #
    # Resolve that EUR company BY NAME, never by scanning for `default_currency`.
    # `frappe.db.get_value` takes no `order_by` and defaults to `creation DESC`, so a
    # currency scan returns the NEWEST EUR company -- whatever a co-tenant suite created
    # last (measured on test_site_2 with 30 EUR companies present: `TEST EBkh Cleanup Cov
    # Co`, an e_boekhouden fixture; one of the 30, `EBH Migration Test Co`, has no
    # `default_receivable_account` and no `default_income_account` at all -- the
    # chart-less company whose borrow produced the 101 failures in #237). This seeder is
    # the WORST place in the app for that: it is called from `before_tests` AND from
    # `ensure_member_test_masters` (46 mentions across 19 test modules, in
    # setUpClass/setUp bodies), and it commits -- so a wrong pick sticks for the rest of
    # the run and is inherited by every test that reads the single.
    #
    # `_Test Company 2` is erpnext's own EUR fixture (see
    # erpnext/setup/doctype/company/test_records.json: EUR/Germany, and `before_tests`
    # above loads the whole Company test-record set), so it is deterministic, EUR, and
    # carries a real chart of accounts (measured on test_site_2: 109 accounts,
    # `Debtors - _TC2`, `Sales - _TC2`). `_Test Company` is the INR second choice only
    # because it is the one erpnext fixture that is always present -- the same ladder
    # `ensure_default_company` above already uses. Deliberately NOT
    # `get_eur_test_company()`: that builds a chart of accounts and commits, which is not
    # something to trigger from inside a setUpClass helper 46 test modules call.
    configured_company = frappe.db.get_single_value("Verenigingen Settings", "company")
    if not configured_company or not frappe.db.exists("Company", configured_company):
        company = (
            frappe.db.get_value("Company", "_Test Company 2", "name")
            or frappe.db.get_value("Company", "_Test Company", "name")
            or frappe.db.get_value("Company", {}, "name")
        )
        if company:
            frappe.db.set_single_value("Verenigingen Settings", "company", company)
            frappe.db.commit()

    # Clear a stale global ``default_warehouse`` default that belongs to a
    # company OTHER than Verenigingen Settings.company. ERPNext auto-fills the
    # ItemDefault.default_warehouse Link field from this global default when it
    # is left empty; if that warehouse belongs to a different company, the
    # membership Item insert (a non-stock service item that needs no warehouse)
    # fails with "Warehouse <x> doesn't belong to Company <y>", which surfaces
    # as "Unable to create membership item" and breaks the whole
    # approval -> invoice path. A snapshot/CI site can carry a leftover default
    # from an unrelated company's tests (e.g. "Stores - TQC" from "Test Quality
    # Company"). Production sites set this default to a warehouse of their own
    # company, so this only bites isolated test runs.
    # Unguarded: every statement is a read or an existence-gated clear, so there
    # is no expected failure to absorb. If this does not take, the leftover
    # default stays and the membership Item insert fails with "Warehouse <x>
    # doesn't belong to Company <y>" -- which is the failure the comment above
    # describes, arriving without naming this cause (#309).
    ver_company = frappe.db.get_single_value("Verenigingen Settings", "company")
    global_wh = frappe.defaults.get_global_default("default_warehouse")
    if global_wh:
        wh_company = frappe.db.get_value("Warehouse", global_wh, "company")
        if wh_company and ver_company and wh_company != ver_company:
            frappe.defaults.clear_default("default_warehouse")
            frappe.db.commit()


def _seed_default_leaf_customer_group():
    """Ensure Selling Settings.customer_group and the user default both
    point at a leaf (is_group=0).

    Creates "Individual" (or reuses any leaf) under the root if needed.

    Both the Single and the user-level default must agree on a leaf:
    - The Single is read by `services.customer_group_resolver` and by
      ERPNext's Customer form defaults.
    - The user-level default (`frappe.db.set_default("customer_group", ...)`)
      is what `frappe.new_doc("Customer")` inherits when the caller doesn't
      set the field explicitly. ERPNext's Customer controller would reject
      a root-group inherited value with "Cannot select a Group type
      Customer Group".
    """
    leaf = frappe.db.get_value(
        "Customer Group", {"name": "Individual", "is_group": 0}, "name"
    ) or frappe.db.get_value("Customer Group", {"is_group": 0}, "name", order_by="name asc")

    if not leaf:
        # No leaf exists — create "Individual" under the root.
        root = frappe.db.get_value(
            "Customer Group", {"is_group": 1, "parent_customer_group": ["in", ("", None)]}, "name"
        )
        if not root:
            # No tree at all (unlikely after erpnext_before_tests, but safe).
            return
        group = frappe.new_doc("Customer Group")
        group.customer_group_name = "Individual"
        group.parent_customer_group = root
        group.is_group = 0
        group.insert(ignore_permissions=True)
        leaf = group.name
        frappe.db.commit()

    current_single = frappe.db.get_single_value("Selling Settings", "customer_group")
    current_default = frappe.db.get_default("customer_group")
    needs_commit = False
    if current_single != leaf:
        frappe.db.set_single_value("Selling Settings", "customer_group", leaf)
        needs_commit = True
    if current_default != leaf:
        frappe.db.set_default("customer_group", leaf)
        needs_commit = True
    if needs_commit:
        frappe.db.commit()

    # Give the leaf Customer Group a default selling Price List. ERPNext resolves
    # Sales Invoice.selling_price_list (a reqd field) from the Customer's, then
    # the Customer Group's, default_price_list — NOT from Selling Settings (see
    # erpnext.accounts.party.set_price_list / get_default_price_list). On a fresh
    # CI/snapshot site the seeded "Individual" group has none, so the membership
    # invoice insert fails with a MandatoryError on selling_price_list /
    # price_list_currency / plc_conversion_rate, which surfaces as the swallowed
    # "Failed to create membership invoice". Prefer a selling Price List whose
    # currency matches the company configured in Verenigingen Settings so the
    # conversion rate resolves to 1.0.
    if not frappe.db.get_value("Customer Group", leaf, "default_price_list"):
        company_currency = None
        ver_company = frappe.db.get_single_value("Verenigingen Settings", "company")
        if ver_company:
            company_currency = frappe.db.get_value("Company", ver_company, "default_currency")
        price_list = None
        if company_currency:
            price_list = frappe.db.get_value(
                "Price List",
                {"selling": 1, "enabled": 1, "currency": company_currency},
                "name",
                order_by="name asc",
            )
        price_list = price_list or frappe.db.get_value(
            "Price List", {"selling": 1, "enabled": 1}, "name", order_by="name asc"
        )
        if price_list:
            frappe.db.set_value(
                "Customer Group", leaf, "default_price_list", price_list, update_modified=False
            )
            frappe.db.commit()


def _seed_mijnrood_sync_settings_dummy_credentials():
    """Populate the reqd fields on MijnRood Sync Settings with placeholder
    test-fixture values.

    Fields seeded: ssh_host, ssh_username, db_name, db_username, db_password.
    Tests that mutate the Single via ``.save(ignore_permissions=True)``
    (mainly the StatusMappingSetupMixin in event_application tests) cascade
    MandatoryError on a fresh CI site where the Singles row is empty.

    ``flags.ignore_mandatory = True`` is set on the seeder's save only —
    it bypasses ``_validate_mandatory`` so we can populate any subset of
    empty reqd fields in one pass. It has nothing to do with how the
    password is stored: ``Document._save_passwords`` always runs as part
    of ``save()`` and writes the value encrypted to the ``__Auth`` table,
    replacing the in-memory attribute with the masked asterisk string.
    Plaintext never lands in ``tabSingles``. Subsequent test ``.save()``
    calls don't carry the flag but validate cleanly because all five
    fields are now populated.

    The credentials are placeholders, not "nowhere-used dummies": they
    are written to the DB. They're safe because the event_application
    test path never opens an SFTP/DB connection — the only consumer is
    the scheduled sync job, which is gated by ``settings.enabled=0``
    (the default and not touched here).

    Idempotent: returns early if all reqd fields already have values.
    """
    if not frappe.db.exists("DocType", "MijnRood Sync Settings"):
        # mijnrood_sync module not installed on this site; nothing to do.
        return

    settings = frappe.get_single("MijnRood Sync Settings")
    defaults = {
        "ssh_host": "test.mijnrood.invalid",
        "ssh_username": "test_user",
        "db_name": "test_db",
        "db_username": "test_user",
    }

    dirty = False
    for field, dummy in defaults.items():
        if not settings.get(field):
            settings.set(field, dummy)
            dirty = True

    if not settings.get_password("db_password", raise_exception=False):
        settings.db_password = "test_db_password"
        dirty = True

    if not dirty:
        return

    settings.flags.ignore_mandatory = True
    settings.save(ignore_permissions=True)
    frappe.db.commit()


def _seed_default_team_roles():
    """Create the default Team Role master records for the test run.

    Delegates to the production seeder
    ``verenigingen.setup.create_default_team_roles``, which is idempotent (it
    checks ``frappe.db.exists("Team Role", name)`` per role and commits once).
    The production function prints progress to stdout; we suppress that here to
    keep test output clean.
    """
    if not frappe.db.exists("DocType", "Team Role"):
        # Team Role doctype not installed on this site; nothing to do.
        return

    import contextlib
    import io

    from verenigingen.setup import create_default_team_roles

    with contextlib.redirect_stdout(io.StringIO()):
        create_default_team_roles()
