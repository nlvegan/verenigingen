"""Rescore closed churn goals from their stored churn and target (#4734).

The old scoring was higher-is-better: 10% churn against a 5% target was stored as Achieved at 200%, zero
churn as Missed at 0%. A closed goal is not recalculated any more, so those results would stay. Members are
not recounted: the count uses today's members, not those of the period. Goals that are not final yet are
left to the daily job. Idempotent.
"""

import frappe


def execute():
    if not frappe.db.table_exists("Membership Goal"):
        return

    closed = frappe.get_all(
        "Membership Goal",
        filters={"goal_type": "Churn Reduction", "status": ["in", ["Achieved", "Missed"]]},
        pluck="name",
    )
    for name in closed:
        goal = frappe.get_doc("Membership Goal", name)
        if not goal.has_final_status():
            continue
        goal.score_current_value()
        # Not save(): last_updated must keep saying when the churn was measured.
        frappe.db.set_value(
            "Membership Goal",
            name,
            {"achievement_percentage": goal.achievement_percentage, "status": goal.status},
            update_modified=False,
        )
