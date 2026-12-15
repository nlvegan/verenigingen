# -*- coding: utf-8 -*-
# Copyright (c) 2026, Verenigingen Contributors
# See license.txt

"""
Error Log guard for the Verenigingen test suite.

WHY THIS EXISTS
---------------
Verenigingen production code logs-and-swallows pervasively: a code path catches an
exception, calls ``frappe.log_error(...)``, and returns ``None`` / continues instead
of raising. There are ~2,150 ``frappe.log_error`` call sites across ~480 non-test
modules. The failure mode this creates for tests:

    A test exercises a broken code path -> production code catches the failure and
    writes an Error Log -> the test asserts on the (now-empty / fallback) return
    value -> the test PASSES GREEN while a real bug silently logged an error.

This mixin closes that gap two ways:

1. An automatic, opt-in-to-fail check wired into both base test classes' tearDown.
   By default it only WARNS (preserving historical behaviour). Set the environment
   variable ``VERENIGINGEN_FAIL_ON_ERROR_LOG=1`` to make any Error Log written during
   a test fail that test.

   THE FLAG IS AN AUDIT TOOL, NOT A CI GATE -- AND THAT IS A DECISION, NOT AN OVERSIGHT
   ....................................................................................
   It is set NOWHERE in ``.github/`` or ``scripts/``, deliberately. The whole suite was
   run under it on 2026-06-20 (sharded 6 ways, see
   ``docs/plans/2026-06-20-error-log-guard-and-fail-mode-audit-handoff.md``): roughly
   **1,066 of ~11,000 tests flipped, ~9.5%**, and the overwhelming majority were test
   artifacts rather than product bugs, in four recurring shapes:

     1. async work outliving rolled-back data (a test enqueues a job, tearDown rolls
        back, the job then logs "X not found" -- impossible in production);
     2. no background worker in tests ("Too many queued background jobs");
     3. missing external config (Mollie / SMTP / HTTP / rate-limit);
     4. dual fiscal-year env state ("Fiscal Year Auto-Creation Error", 398x).

   Turning it on in CI would therefore require ~1k ``expectErrorLog`` annotations
   documenting noise, which buys nothing and adds a mute to every one of those tests.
   That audit did find seven real product bugs, which is what the flag is *for*: run it
   over a module or a sweep's new tests, triage, then turn it back off.

   Spot-checked 2026-09-14 on ``aac02e8a1``, because that ~9.5% is three months old and
   a stale figure is a bad basis for a live decision. The failures are CONCENTRATED, not
   uniform:

     * a whole-suite run under the flag, STOPPED partway, got through **1,136 tests
       across 81 modules (38 of them SEPA) with ZERO flipped**. Frappe runs modules in
       roughly alphabetical order, so it had reached ``verenigingen.tests.*`` and
       ``verenigingen.tests.sepa.*`` and had NOT yet reached ``tests.payment``,
       ``tests.financial`` or ``tests.www`` -- i.e. it never touched the gateway- and
       enqueue-heavy modules where the artifacts live. That is a partial run and a
       hand-picked-by-accident sample, not a clean negative; the module list is in the
       #1118 thread so the figure is reproducible.
     * ``verenigingen.tests.payment.test_mollie_reconciliation_engine`` alone flipped
       **9 of 39 (23%)**, and ``tests.www.test_mollie_www_pages_coverage`` **2 of 15**.

   So do not infer "the artifacts are gone" from a green run over modules that never
   touch a gateway or an enqueue -- and equally, do not infer the 9.5% applies evenly.
   The shape the 2026-06-20 audit described is intact.

   So do NOT read a green CI run as evidence that a test declared its Error Log writes,
   and do not "fix" the flag's absence from CI. For a specific block that must log
   nothing, use ``assertNoErrorLog()`` (below), which fails regardless of the flag.

2. An explicit ``assertNoErrorLog()`` context manager that fails REGARDLESS of the
   env flag, so a sweep / new test can assert a specific block logs nothing, and its
   positive counterpart ``assertErrorLog()`` for a block that MUST log. Those two are
   the real assertions in this module. ``expectErrorLog()`` is NOT one -- it only mutes
   the automatic check, and since that check merely warns by default, a test that calls
   it and nothing else asserts nothing at all (#1112).

CAVEAT
------
``frappe.log_error()`` normally does a plain ``insert()`` in the current transaction,
so a same-connection query sees it immediately (read-your-own-writes) -- which is why
the capture MUST happen before tearDown's rollback. The one path this does NOT catch
is ``log_error(..., defer_insert=True)`` or logging while ``frappe.flags.read_only``
is set: those queue to Redis and flush after the request, so they are invisible to an
in-process query. That is an accepted, documented limitation.
"""

import os
from contextlib import contextmanager

import frappe

from verenigingen.tests.harness_logger import get_harness_logger

# Environment variable that flips the automatic tearDown check from warn -> fail.
FAIL_ON_ERROR_LOG_ENV = "VERENIGINGEN_FAIL_ON_ERROR_LOG"

# Substrings that are ALWAYS ignored by the guard (framework noise that is not a
# product error). Keep this list conservative -- anything added here hides real
# errors from every test. Prefer per-test ``expectErrorLog(...)`` over editing this.
DEFAULT_IGNORE_PATTERNS = ()

_TRUTHY = {"1", "true", "yes", "on"}


def fail_on_error_log_enabled() -> bool:
    """Return True when the automatic tearDown check should FAIL (not just warn)."""
    return str(os.environ.get(FAIL_ON_ERROR_LOG_ENV, "")).strip().lower() in _TRUTHY


def _row_matches(row, patterns) -> bool:
    """True if any ``pattern`` appears in the row's method (title) or error body."""
    haystack = f"{row.get('method') or ''}\n{row.get('error') or ''}"
    return any(pattern in haystack for pattern in patterns)


def format_error_log_failure(rows, prefix=None) -> str:
    """Human-readable summary of unexpected Error Log rows for an assertion message."""
    header = prefix or f"{len(rows)} unexpected Error Log entr{'y' if len(rows) == 1 else 'ies'} during test"
    lines = [header]
    for row in rows[:10]:
        title = (row.get("method") or "Error").splitlines()[0][:120]
        body = (row.get("error") or "").strip().replace("\n", " ")[:300]
        lines.append(f"  - [{row.get('creation')}] {title}: {body}")
    if len(rows) > 10:
        lines.append(f"  ... and {len(rows) - 10} more")
    lines.append(
        "  (wrap intentional error-logging in `with self.assertRaises(...)`/`self.expectErrorLog(...)`,"
        " or fix the swallowed error)"
    )
    return "\n".join(lines)


class ErrorLogGuardMixin:
    """
    Adds Error Log detection to a test case.

    The concrete base class is responsible for calling, in its own tearDown:
      * ``self._capture_test_error_logs()`` -- FIRST, before any rollback, and
      * ``self._finalize_error_log_check()`` -- LAST, after cleanup, so a raised
        failure does not skip teardown cleanup.

    It must also set ``self._test_start_time`` (a ``frappe.utils.now()`` string) in
    setUp; if it is missing the check is a no-op.
    """

    def expectErrorLog(self, *patterns):
        """Mark substrings as expected so the AUTOMATIC tearDown check ignores matching
        Error Log rows for the remainder of this test. This does NOT relax an explicit
        ``assertNoErrorLog()`` block -- pass that block its own ``ignore=`` instead."""
        existing = list(getattr(self, "_expected_error_log_patterns", ()))
        existing.extend(patterns)
        self._expected_error_log_patterns = tuple(existing)
        self._register_expected_error_log_cleanup()

    def _register_expected_error_log_cleanup(self):
        """``tabError Log`` is MyISAM, so a row an expected-error test provokes survives
        the rollback and accumulates run after run (#2633). Delete it once the test is
        over. ``addCleanup`` runs after tearDown, so the automatic check has already
        captured (and judged) every row first -- its behaviour is unchanged."""
        if not getattr(self, "_expected_error_log_cleanup_registered", False):
            self._expected_error_log_cleanup_registered = True
            self.addCleanup(self._delete_expected_error_logs)

    def _delete_expected_error_logs(self):
        """Delete rows matching the expected patterns that were created after THIS test
        started. Scoping by the start marker (not title alone) keeps a pre-existing
        same-title row, which a title-only delete would wrongly remove (#1174).

        Trade-off: this deletes ANY process's row matching the expected patterns (title or
        body substring) created in this test's window -- e.g. an RQ worker's genuine error --
        not only rows this test wrote. That is exactly the set the automatic check already
        ignores for this test, so nothing the guard would have reported is removed."""
        start = getattr(self, "_test_start_time", None)
        patterns = tuple(getattr(self, "_expected_error_log_patterns", ()))
        if not start or not patterns:
            return
        try:
            rows = frappe.get_all(
                "Error Log", filters={"creation": [">=", start]}, fields=["name", "method", "error"]
            )
            names = [r.name for r in rows if _row_matches(r, patterns)]
            if names:
                frappe.db.delete("Error Log", {"name": ["in", names]})
        except Exception as e:  # cleanup must never fail the test
            get_harness_logger("error-log-guard").error("Expected Error Log cleanup failed: %s", e)

    def _ignored_patterns(self, extra=None, *, use_expected=True):
        # ``use_expected`` folds in the per-test expectErrorLog() set. The automatic
        # tearDown check honours it; the explicit assertNoErrorLog() does NOT, so an
        # expected title still trips an assertion deliberately wrapped around a block.
        expected = tuple(getattr(self, "_expected_error_log_patterns", ())) if use_expected else ()
        return tuple(DEFAULT_IGNORE_PATTERNS) + expected + tuple(extra or ())

    def _error_logs_since(self, start, *, ignore=None, before_names=None, use_expected=True):
        """Return Error Log rows created at/after ``start`` (a datetime or now-string),
        excluding any name in ``before_names`` and any matching an ignore pattern."""
        if not start:
            return []
        rows = frappe.get_all(
            "Error Log",
            filters={"creation": [">=", start]},
            fields=["name", "method", "error", "creation"],
            order_by="creation desc",
        )
        if before_names:
            rows = [r for r in rows if r.name not in before_names]
        patterns = self._ignored_patterns(ignore, use_expected=use_expected)
        if patterns:
            rows = [r for r in rows if not _row_matches(r, patterns)]
        return rows

    @contextmanager
    def assertNoErrorLog(self, *, ignore=None, msg=None):
        """Fail if the wrapped block writes any (non-ignored) Error Log row.

        Unlike the automatic tearDown check this ALWAYS fails -- it does not depend on
        the ``VERENIGINGEN_FAIL_ON_ERROR_LOG`` env var. Use it around the specific call
        a test exercises::

            with self.assertNoErrorLog():
                result = some_module.do_the_thing(member)
            self.assertEqual(result.status, "ok")

        Prefer putting this OUTERMOST around any ``assertRaises`` that catches the
        block's exception -- e.g. ``with self.assertNoErrorLog(): with
        self.assertRaises(ValueError): ...`` -- so a mismatch between "raised" and
        "logged" is diagnosed at the layer that actually saw both. The check now
        runs regardless of nesting (see below), but the outermost order still gives
        the clearer failure when the block does something other than exactly what
        was expected.

        Runs its check even when the wrapped block raises -- via ``try/finally``,
        not a bare ``yield`` -- so nesting this INSIDE an ``assertRaises`` no longer
        makes it inert::

            with self.assertRaises(ValueError):
                with self.assertNoErrorLog():
                    frappe.log_error(title="x", message="y")
                    raise ValueError("boom")

        now FAILS (an ``AssertionError`` reporting the unexpected row, chained via
        ``__cause__`` to the original ``ValueError`` so both are visible in the
        traceback) instead of silently passing. When the block raises and nothing
        was logged, that original exception still propagates unmasked -- the guard
        only ever substitutes its own failure for the body's when it actually found
        a violation.

        This applies to ``self.skipTest(...)`` too: a violation found while the
        block is skipping turns the skip into a FAILURE (the ``AssertionError``
        replaces the ``SkipTest``, chained the same way) rather than silently
        letting the test skip past a real Error Log write. A clean skip (nothing
        logged) still skips normally.
        """
        marker = frappe.utils.now_datetime()
        before = {
            r.name for r in frappe.get_all("Error Log", filters={"creation": [">=", marker]}, fields=["name"])
        }
        body_exc = None
        try:
            yield
        except BaseException as exc:
            body_exc = exc
            raise
        finally:
            new = self._error_logs_since(marker, ignore=ignore, before_names=before, use_expected=False)
            if new:
                failure = self.failureException(format_error_log_failure(new, prefix=msg))
                if body_exc is not None:
                    raise failure from body_exc
                raise failure

    @contextmanager
    def assertErrorLog(self, *patterns, msg=None):
        """Fail unless the wrapped block writes a matching Error Log row.

        The positive counterpart to ``assertNoErrorLog()`` -- use it when a test's
        whole point is that a code path DOES log an error (a security rejection, a
        swallowed-exception fallback, etc.)::

            with self.assertErrorLog("Payment Status Security"):
                self.page.validate_and_return(...)

        ``patterns`` are substrings matched the same way ``assertNoErrorLog(ignore=)``
        matches them (any pattern present in the row's title or body counts). With no
        patterns given, any Error Log row written inside the block satisfies it.

        Scoped to rows created INSIDE this block, by name -- not a bare table count or
        "does a matching row exist anywhere". ``tabError Log`` is MyISAM
        (non-transactional), so rows from earlier in this test, or from an earlier
        test entirely, survive any rollback; scoping by name (like
        ``assertNoErrorLog``) is what keeps those from producing a false pass here.

        This does NOT suppress the automatic tearDown check -- the row it expects is
        still "unexpected" to that check unless the test also calls
        ``self.expectErrorLog(...)`` for the same pattern.

        Prefer putting this OUTERMOST around any ``assertRaises`` that catches the
        block's exception, for the same reason as ``assertNoErrorLog()`` -- but the
        check below now runs regardless of nesting.

        Runs its check even when the wrapped block raises -- via ``try/finally``,
        not a bare ``yield`` -- so nesting this INSIDE an ``assertRaises`` no longer
        makes it inert::

            with self.assertRaises(ValueError):
                with self.assertErrorLog("Some Pattern"):
                    raise ValueError("boom -- and nothing was logged")

        now FAILS (an ``AssertionError`` naming the missing pattern, chained via
        ``__cause__`` to the original ``ValueError``) instead of silently passing.
        When the block raises AND a matching row WAS written, the assertion is
        already satisfied and the original exception propagates unmasked.

        This applies to ``self.skipTest(...)`` too: skipping without having
        written a matching row turns the skip into a FAILURE (the
        ``AssertionError`` replaces the ``SkipTest``, chained the same way)
        instead of silently skipping past an assertion that was never satisfied.
        A skip AFTER a matching row was written still skips normally.
        """
        marker = frappe.utils.now_datetime()
        before = {
            r.name for r in frappe.get_all("Error Log", filters={"creation": [">=", marker]}, fields=["name"])
        }
        body_exc = None
        try:
            yield
        except BaseException as exc:
            body_exc = exc
            raise
        finally:
            rows = frappe.get_all(
                "Error Log",
                filters={"creation": [">=", marker]},
                fields=["name", "method", "error", "creation"],
                order_by="creation desc",
            )
            rows = [r for r in rows if r.name not in before]
            matching = [r for r in rows if _row_matches(r, patterns)] if patterns else rows
            if not matching:
                if msg:
                    failure = self.failureException(msg)
                elif patterns:
                    failure = self.failureException(
                        f"Expected an Error Log matching {patterns!r} to be written, but none was"
                    )
                else:
                    failure = self.failureException(
                        "Expected an Error Log to be written inside this block, but none was"
                    )
                if body_exc is not None:
                    raise failure from body_exc
                raise failure

    @contextmanager
    def production_validation(self):
        """Run the wrapped block with ``frappe.flags.in_import`` forced ``False`` so
        ERPNext's import-only validation suppressions do NOT mask production behaviour.

        ``EnhancedTestCase.setUp`` sets ``frappe.flags.in_import = True`` to bypass
        user-creation throttling. As a side effect ERPNext skips/self-heals several
        validations whenever ``in_import`` is set -- most consequentially
        ``validate_due_date()`` (accounts_controller.py), which silently clamps a
        ``due_date`` that falls before ``posting_date`` instead of raising. That hid a
        real retroactive-billing bug from the ENTIRE suite (the dues invoice generator
        emitted a past due_date; ERPNext logged-and-swallowed it 641x; see commit
        6efbaf41). Production invoice generation runs with ``in_import`` False.

        Wrap any submission/validation you want to mirror production in this block::

            with self.production_validation():
                invoice = schedule.generate_invoice(force=True)
            self.assertGreaterEqual(getdate(invoice.due_date), getdate(invoice.posting_date))

        Restores the prior flag value on exit, including on exception. Note: with the
        flag off, user-creation throttling is back in effect, so do not create Users
        inside the block -- only wrap the operation whose validation you care about.
        """
        saved = getattr(frappe.flags, "in_import", False)
        frappe.flags.in_import = False
        try:
            yield
        finally:
            frappe.flags.in_import = saved

    # --- hooks the concrete base class wires into its tearDown ---------------

    def _capture_test_error_logs(self):
        """Snapshot Error Log rows created during this test. MUST be called at the top
        of tearDown, before any rollback (an uncommitted log_error is erased by it)."""
        try:
            self._captured_error_logs = self._error_logs_since(getattr(self, "_test_start_time", None))
        except Exception as e:  # never let the guard's own bookkeeping break a test
            # get_harness_logger, NOT frappe.logger(): the latter writes only to
            # logs/frappe.log, which CI does not surface -- so a guard that had
            # stopped capturing anything would say so nowhere (#433).
            get_harness_logger("error-log-guard").error("Error Log guard capture failed: %s", e)
            self._captured_error_logs = []

    def _finalize_error_log_check(self):
        """Warn, or fail when the env flag is set, on captured Error Log rows. MUST be
        called at the END of tearDown so cleanup still runs before any raise."""
        rows = getattr(self, "_captured_error_logs", None)
        if not rows:
            return
        summary = format_error_log_failure(
            rows, prefix=f"Errors logged during test {getattr(self, '_testMethodName', '?')}"
        )
        if fail_on_error_log_enabled():
            raise AssertionError(summary)
        # No logger call here on purpose: the `print` below is what a CI reader
        # actually sees. A bare `frappe.logger().error(summary)` used to sit above
        # it, writing the same string a second time to logs/frappe.log -- which CI
        # does not upload -- so it was invisible duplication (#485).
        print(f"WARNING: {summary}")
