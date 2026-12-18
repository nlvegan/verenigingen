# verenigungen/setup/critical_operation_rules_setup.py
"""
Setup Critical Operation Rules during app installation.

This module loads COR fixtures only during initial app install,
preventing migrations from overwriting user customizations to
rate limits, required roles, etc.

New rules can be added to fixture files and will be created if
they don't exist, but existing rules won't be modified.

Why migrate needs a guard of its own (#3782): leaving COR out of hooks.fixtures
does NOT keep `bench migrate` away from the rows. frappe.utils.fixtures.sync_fixtures
imports EVERY *.json under fixtures/ whatever hooks.fixtures declares, and import_doc
deletes and re-inserts a row of the same name, so a tuned rate limit went back to the
shipped value on each migrate. The before_migrate / after_migrate pair below takes a
snapshot of every rule first and puts the snapshot back after sync_fixtures ran.
Outcome per row: an existing row is kept exactly as the site had it (so a changed
default or a fixed value in a newer shipped rule does NOT reach an existing row; use a
patch for that, as the add_*_critical_operation_rule patches do); a row the site lacks
is created from the shipped JSON by the same sync_fixtures import.
Also worth knowing: migrate rewrites all ~2100 shipped rows on every run and the restore
then repairs the tuned ones (cheap: one query before, one after); and deleting a shipped
rule does NOT disable it, migrate re-creates it from the JSON, so set enabled=0 instead.
"""

import json
from pathlib import Path

import frappe


def setup_critical_operation_rules():
    """
    Import Critical Operation Rules from fixture files.

    Only creates rules that don't already exist, preserving any
    user customizations to existing rules.
    """
    print("  Setting up Critical Operation Rules...")

    fixtures_dir = Path(__file__).parent.parent / "fixtures"
    fixture_files = [
        "critical_operation_rule.json",
        "critical_operation_rule_ponto_debug.json",
        "critical_operation_rule_balance_transactions.json",
        "critical_operation_rule_payment_recovery.json",
    ]

    created_count = 0
    skipped_count = 0
    errors = []

    for fixture_file in fixture_files:
        fixture_path = fixtures_dir / fixture_file
        if not fixture_path.exists():
            print(f"    Fixture file not found: {fixture_file}")
            continue

        try:
            with open(fixture_path, "r") as f:
                rules = json.load(f)

            for rule_data in rules:
                rule_name = rule_data.get("name")
                if not rule_name:
                    continue

                # Check if rule already exists
                if frappe.db.exists("Critical Operation Rule", rule_name):
                    skipped_count += 1
                    continue

                # Create new rule
                try:
                    doc = frappe.get_doc(rule_data)
                    doc.insert(ignore_permissions=True)
                    created_count += 1
                except Exception as e:
                    errors.append(f"{rule_name}: {str(e)}")

        except json.JSONDecodeError as e:
            errors.append(f"Invalid JSON in {fixture_file}: {str(e)}")
        except Exception as e:
            errors.append(f"Error reading {fixture_file}: {str(e)}")

    # Commit the changes
    if created_count > 0:
        frappe.db.commit()

    print(f"    Created {created_count} new rules, skipped {skipped_count} existing")

    if errors:
        print(f"    Errors: {len(errors)}")
        for error in errors[:5]:  # Show first 5 errors
            print(f"      - {error}")

    return {
        "created": created_count,
        "skipped": skipped_count,
        "errors": errors,
    }


def add_missing_critical_operation_rules():
    """
    Add any missing Critical Operation Rules from fixture files.

    This can be called manually or via a patch to add new rules
    without affecting existing ones.

    Usage:
        bench --site your-site execute \
            verenigingen.setup.critical_operation_rules_setup.add_missing_critical_operation_rules
    """
    return setup_critical_operation_rules()


_SNAPSHOT_FLAG = "cor_pre_migrate_snapshot"


def snapshot_critical_operation_rules():
    """before_migrate: remember every rule as the site has it, before sync_fixtures."""
    rows = frappe.get_all("Critical Operation Rule", fields=["*"], limit_page_length=0)
    setattr(frappe.local.flags, _SNAPSHOT_FLAG, {row["name"]: row for row in rows})


def restore_site_critical_operation_rules():
    """after_migrate: undo what sync_fixtures did to rules that already existed.

    A rule the snapshot does not know (new on this site) is left as the fixture made it.
    Does nothing when no snapshot was taken (e.g. install-app, which has no before_migrate).
    """
    snapshot = getattr(frappe.local.flags, _SNAPSHOT_FLAG, None)
    if not snapshot:
        return 0
    setattr(frappe.local.flags, _SNAPSHOT_FLAG, None)

    restored = 0
    current = {
        r["name"]: r for r in frappe.get_all("Critical Operation Rule", fields=["*"], limit_page_length=0)
    }
    for name, before in snapshot.items():
        after = current.get(name)
        if after is None:
            continue  # deleted on the site: sync_fixtures re-created it only if shipped
        # A column a patch dropped since the snapshot is not in `after` (#4081): it would read as None,
        # count as changed, and set_value would write to a column that no longer exists.
        changed = {k: v for k, v in before.items() if k != "name" and k in after and after[k] != v}
        if changed:
            frappe.db.set_value("Critical Operation Rule", name, changed, update_modified=False)
            restored += 1

    if restored:
        frappe.cache().delete_value("critical_operation_rules")
        frappe.cache().delete_keys("critical_operation_rule:")
    return restored


def carry_patched_values_into_snapshot(name, values):
    """A patch that changes a rule's value during migrate must tell the snapshot (#4517).

    before_migrate snapshots every rule, patches run next, sync_fixtures after, and the
    after_migrate restore then puts the snapshot's value back on any row whose value
    differs from it: a patch that only edited the row is undone by the same migrate.
    Updating the snapshot entry makes the patched value the one the restore keeps. A no-op
    when no snapshot was taken (a direct call, a test) or the rule is not in it.
    """
    snapshot = getattr(frappe.local.flags, _SNAPSHOT_FLAG, None)
    if snapshot and name in snapshot:
        snapshot[name].update(values)
