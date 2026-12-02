"""Surface MijnRood role mappings that seat a board member without creating a Volunteer (#2511).

`validate_role_mapping` now refuses `add_to_chapter_board=1` with `create_volunteer=0`, as it already did
for team and role. A row saved before that is NOT rewritten (maintainer ruling 2026-12-02): this patch only
reports it, because until staff fix it every save of MijnRood Sync Settings is refused and the board step
never seats a Volunteer-less member. Read-only and idempotent: it writes one Error Log row per run that
finds any, and nothing when there are none.
"""

import frappe

SETTINGS = "MijnRood Sync Settings"
ROW_DOCTYPE = "MijnRood Role Mapping"
TITLE = "MijnRood Role Mapping: board add without Volunteer creation"


def find_offending_rows():
    return frappe.get_all(
        ROW_DOCTYPE,
        filters={
            "parenttype": SETTINGS,
            "parent": SETTINGS,
            "add_to_chapter_board": 1,
            "create_volunteer": 0,
        },
        fields=["idx", "mijnrood_role", "chapter_role"],
        order_by="idx",
    )


def execute():
    if not frappe.db.exists("DocType", ROW_DOCTYPE):
        return

    rows = find_offending_rows()
    if not rows:
        return

    lines = [f"Row {row.idx} ({row.mijnrood_role}), Bestuursrol {row.chapter_role}" for row in rows]
    message = (
        "These MijnRood Sync Settings role mapping rows have 'Toevoegen aan Afdelingsbestuur' checked but "
        "'Maak Vrijwilliger Aan' unchecked. They never seat a member who has no Volunteer record, and "
        "Settings can no longer be saved until each row either checks 'Maak Vrijwilliger Aan' or unchecks "
        "the board option (#2511). Nothing was changed.\n" + "\n".join(lines)
    )
    print(f"{TITLE}: {len(rows)} row(s)\n" + "\n".join(lines))
    frappe.log_error(title=TITLE, message=message)
