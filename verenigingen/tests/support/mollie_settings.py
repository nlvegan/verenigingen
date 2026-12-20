"""Pin the Singles a Mollie money-path test needs, and put them back.

``Verenigingen Settings`` and ``Mollie Settings`` are Singles shared with every
co-tenant test in the shard, so a test that points them at its own fixtures has
to restore them -- and it has to do so through ``addCleanup``, because a
``tearDown`` restore is discarded by the base cleanup that runs after it.

Registered per test rather than per class: these tests build their accounts in
``setUp``, so there is nothing to point the Singles at until then. Contrast
:mod:`verenigingen.tests.support.verenigingen_settings`, which owns the
*company* pin at class scope for the whole suite.

The restores commit, deliberately. ``addCleanup`` is LIFO and the framework
registers its rollback first, so an uncommitted restore is thrown away by the
very next cleanup and the pin leaks permanently (#312).
"""

import frappe


def clear_mollie_config_cache() -> None:
    """Drop MollieConfigurationService's cached settings.

    It caches in Redis, which survives the harness rollback -- so a test that
    changes ``Mollie Settings`` and does not clear this reads the previous
    value, and the next test reads *this* one.
    """
    from verenigingen.verenigingen_payments.services.mollie_configuration_service import (
        MollieConfigurationService,
    )

    MollieConfigurationService.clear_cache()


def _pin_single(test_case, doctype, **fields) -> None:
    """Set Single ``doctype`` fields for this test's duration and restore them via ``addCleanup``."""
    previous = {field: frappe.db.get_single_value(doctype, field) for field in fields}

    for field, value in fields.items():
        frappe.db.set_single_value(doctype, field, value)

    def restore():
        for field, value in previous.items():
            frappe.db.set_single_value(doctype, field, value)
        frappe.db.commit()

    test_case.addCleanup(restore)


def pin_verenigingen_settings(test_case, **fields) -> None:
    """Point ``Verenigingen Settings`` fields at this test's fixtures for its duration."""
    _pin_single(test_case, "Verenigingen Settings", **fields)


def pin_payments_settings(test_case, **fields) -> None:
    """Point ``Verenigingen Payments Settings`` fields (e.g. ``dues_income_account``) at this test's fixtures."""
    _pin_single(test_case, "Verenigingen Payments Settings", **fields)


def pin_mollie_settings(test_case, **fields) -> None:
    """Pin other ``Mollie Settings`` fields (e.g. ``payment_processing_fees_account``) for this test's duration."""
    _pin_single(test_case, "Mollie Settings", **fields)


def pin_mollie_settings_bank_account(test_case, account: str) -> None:
    """Point ``Mollie Settings.mollie_bank_account`` (the GL account Mollie writers book to) at ``account``.

    Writers read it before any fallback, so a value leaked by another test (an account of a
    different company) stops every Payment Entry being booked. The cache is dropped on both ends;
    ``addCleanup`` is LIFO, so the cache clear registered first runs AFTER the Single is restored.
    """
    test_case.addCleanup(clear_mollie_config_cache)
    _pin_single(test_case, "Mollie Settings", mollie_bank_account=account)
    clear_mollie_config_cache()


def pin_mollie_test_mode(test_case, test_mode: int) -> None:
    """Force ``Mollie Settings.test_mode`` for this test's duration and put it back via ``addCleanup`` (#3899).

    The flag is shared with every co-tenant class in the shard. The cache is cleared on both ends
    (``addCleanup`` is LIFO, so the clear registered first runs after the restore).
    """
    test_case.addCleanup(clear_mollie_config_cache)
    _pin_single(test_case, "Mollie Settings", test_mode=test_mode)
    clear_mollie_config_cache()


def pin_mollie_clearing_account(test_case, clearing_account: str) -> None:
    """Point ``Mollie Settings.mollie_clearing_account`` at this test's account.

    The cache is cleared on both ends: on the way in so the pin is seen, and on
    the way out so the restored value is.
    """
    previous = frappe.db.get_single_value("Mollie Settings", "mollie_clearing_account")
    frappe.db.set_single_value("Mollie Settings", "mollie_clearing_account", clearing_account)
    clear_mollie_config_cache()
    test_case.addCleanup(_restore_mollie_clearing_account, previous)


def own_mollie_clearing_account(test_class, clearing_account: str | None) -> None:
    """Class-scope ``pin_mollie_clearing_account``: pin in ``setUpClass``, restore at class cleanup (#528).

    Call it AFTER ``super().setUpClass()``. ``addClassCleanup`` is LIFO and the framework's
    rollback was registered first, so this restore runs before it -- and commits for that
    reason (see the module docstring), so it is not discarded. A class that wrote the Single
    with ``save()`` and a bare ``commit()`` left its clearing account behind for every later
    class in the shard, and a later test whose Bank Transaction lookup is scoped by Mollie's
    bank account then saw a configuration it never set up.
    """
    previous = frappe.db.get_single_value("Mollie Settings", "mollie_clearing_account")
    test_class.addClassCleanup(_restore_mollie_clearing_account_at_class_end, previous)
    frappe.db.set_single_value("Mollie Settings", "mollie_clearing_account", clearing_account)
    clear_mollie_config_cache()


def _restore_mollie_clearing_account(previous) -> None:
    """Put ``previous`` back, durably: the commit is the point (see the module docstring)."""
    frappe.db.set_single_value("Mollie Settings", "mollie_clearing_account", previous)
    frappe.db.commit()
    clear_mollie_config_cache()


def _restore_mollie_clearing_account_at_class_end(previous) -> None:
    """Class-cleanup variant: roll back first (#4381).

    It runs ahead of the framework's class rollback, so its commit would otherwise make every
    row a test body left untracked durable. Per-test restores (``pin_mollie_clearing_account``)
    keep the plain version: a rollback there would discard rows a class built in ``setUp``.
    """
    frappe.db.rollback()
    _restore_mollie_clearing_account(previous)
