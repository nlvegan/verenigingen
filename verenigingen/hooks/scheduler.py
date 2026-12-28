# verenigingen/hooks/scheduler.py
"""Scheduled task configuration.

Tasks are organized by frequency. Each task should:
- Be idempotent (safe to run multiple times)
- Handle its own error recovery
- Log meaningful progress information
- Not block for extended periods

Frequencies:
- daily: Runs once per day (typically early morning)
- hourly: Runs every hour
- weekly: Runs once per week
- monthly: Runs once per month
- cron: Custom cron expressions for specific timing
"""

scheduler_events = {
    # =========================================================================
    # DAILY TASKS
    # =========================================================================
    "daily": [
        # Member financial history refresh
        "verenigingen.verenigingen.doctype.member.scheduler.refresh_all_member_financial_histories",
        # Email system integration
        "verenigingen.email.email_group_sync.scheduled_email_group_sync",
        # Core membership system
        "verenigingen.verenigingen.doctype.membership.scheduler.process_expired_memberships",
        "verenigingen.verenigingen.doctype.membership.scheduler.send_renewal_reminders",
        "verenigingen.verenigingen.doctype.membership.scheduler.notify_about_orphaned_records",
        # Dues schedule system
        "verenigingen.services.billing.dues_schedule_auto_creator.auto_create_missing_dues_schedules_scheduled",
        "verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule.generate_dues_invoices",
        "verenigingen.api.fix_stuck_dues_schedule.check_and_notify_stuck_schedules",
        # Analytics and goals
        "verenigingen.verenigingen.doctype.membership_goal.membership_goal.update_all_goals",
        # Termination system maintenance
        "verenigingen.services.termination.termination_utils.process_overdue_termination_requests",
        "verenigingen.services.termination.termination_utils.audit_termination_compliance",
        # Mollie subscriptions of members who left that could not be cancelled yet (#4861)
        "verenigingen.services.termination.mollie_subscription_cancellation.retry_open_cancellations",
        # SEPA mandate management
        "verenigingen.verenigingen.doctype.member.mixins.sepa_mixin.check_sepa_mandate_discrepancies",
        "verenigingen.verenigingen_payments.api.sepa_mandate_management.periodic_sepa_mandate_child_table_sync",
        # Contact request automation
        "verenigingen.verenigingen.doctype.member_contact_request.contact_request_automation.process_contact_request_automation",
        # E-Boekhouden integration
        "verenigingen.e_boekhouden.utils.eboekhouden_api.update_dashboard_data_periodically",
        # Payment processing
        # NOTE: the sweep, not execute_payment_retry itself -- a scheduler entry is
        # called with no arguments, so execute_payment_retry(retry_record=None)
        # returned on its first line and no retry ever ran (#622).
        "verenigingen.verenigingen_payments.utils.payment_retry.execute_scheduled_payment_retries",
        "verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation.reconcile_bank_transactions",
        "verenigingen.verenigingen_payments.utils.sepa_notifications.check_and_send_expiry_notifications",
        # Expense management
        "verenigingen.services.volunteer.native_expense_helpers.refresh_all_expense_approvers",
        "verenigingen.services.volunteer.department_approver_sync.sync_all_department_approvers",
        "verenigingen.services.volunteer.expense_history_batch_processor.process_pending_expense_history_updates",
        # SEPA Direct Debit
        "verenigingen.verenigingen_payments.api.dd_batch_scheduler.daily_batch_optimization",
        # Reset SEPA return failure counts for collections never returned (#3347)
        "verenigingen.services.billing.sepa_return_dunning_service.reset_failures_after_clean_window",
        "verenigingen.verenigingen_payments.doctype.direct_debit_batch.sepa_processor.create_monthly_dues_collection_batch",
        # Membership applications: expire unconfirmed ones, purge finished ones (both ages in Verenigingen Settings)
        "verenigingen.services.member.application.application_record.expire_and_purge_applications",
        # Dormant volunteers' re-applications whose emailed link has expired (#3067)
        "verenigingen.services.volunteer.volunteer_reapplication_service.purge_expired_requests",
        # Analytics
        "verenigingen.verenigingen.doctype.membership_analytics_snapshot.membership_analytics_snapshot.create_scheduled_snapshots",
        # Payment plans
        "verenigingen.verenigingen_payments.doctype.payment_plan.payment_plan.process_overdue_installments",
        # Mollie bulk run cleanup (stuck-runner detection)
        "verenigingen.verenigingen_payments.services.mollie_bulk_run_service.mark_stale_runs_timed_out",
        # Recurring donation charge recovery sweep (#872, part B of #345):
        # Mollie's webhook retry ladder gives up after 26 hours, and nothing
        # retried a charge past that point. Lists each active donation
        # subscription's payments at Mollie directly and books any with no
        # Donation yet.
        "verenigingen.verenigingen_payments.mollie.services.recurring_donation_charge_sweep.sweep_recurring_donation_charges",
        # Mollie refund/chargeback rediscovery (#2140): discovery only ran inside a
        # payment-webhook delivery, so a lost "refunded" delivery was never retried.
        # Lists the account's reversals at Mollie and books any not yet booked
        # through the same discovery + reversal keys the webhook uses.
        "verenigingen.verenigingen_payments.mollie.services.reversal_rediscovery_sweep.sweep_missed_reversals",
        # Security and monitoring
        "verenigingen.utils.security.audit_logging.cleanup_old_audit_logs",
        "verenigingen.utils.alert_manager.run_daily_checks",
        "verenigingen.utils.auth_monitoring.alert_if_auth_issues",
        # Performance monitoring
        "verenigingen.utils.bulk_performance_monitor.run_performance_monitoring",
        "verenigingen.utils.bulk_queue_config.monitor_bulk_queue_health",
        # Address optimization
        "verenigingen.tasks.address_optimization.update_all_member_address_fingerprints",
    ],
    # Long-queue daily: one sync per enabled member-user (#1676).
    "daily_long": [
        "verenigingen.services.member.account.user_role_profile_calculator.nightly_role_profile_sync",
        # Board seats past their to_date (#2875): nothing else ever sets is_active=0 on them. Long
        # queue: the first run clears the whole backlog through full Chapter saves, and a timeout
        # would roll all of them back every day.
        "verenigingen.services.chapter.board_seat_expiry_service.end_lapsed_board_seats",
        # SEPA mandates past their end date (#4905). Long queue: the first run can find many, one save each.
        "verenigingen.verenigingen_payments.services.sepa_mandate_expiry_service.expire_ended_mandates",
    ],
    # =========================================================================
    # HOURLY TASKS
    # =========================================================================
    "hourly": [
        # Security notifications
        "verenigingen.verenigingen.doctype.critical_operation_rule.critical_operation_rule.send_security_policy_change_digest",
        # Analytics alerts
        "verenigingen.verenigingen.doctype.analytics_alert_rule.analytics_alert_rule.check_all_active_alerts",
        # Monitoring
        "verenigingen.utils.alert_manager.run_hourly_checks",
        # Payment history validation
        "verenigingen.utils.payment_history_validator.validate_payment_history_integrity",
        # Bulk operations
        "verenigingen.utils.bulk_retry_processor.process_retry_queues",
        # Amendment processing (moved from daily for faster same-day processing)
        "verenigingen.verenigingen.doctype.contribution_amendment_request.contribution_amendment_request.process_pending_amendments",
        # SEPA pain.002 ingestion - scans inbox for bank status reports, updates batch status
        "verenigingen.services.payment.pain002_ingestion_service.run_pain002_ingestion",
        # Ponto status poll (#1885): safety net for a missed webhook delivery
        "verenigingen.verenigingen_payments.ponto.services.status_poll_service.poll_open_ponto_payment_statuses",
    ],
    # =========================================================================
    # WEEKLY TASKS
    # =========================================================================
    "weekly": [
        # Termination reports
        "verenigingen.services.termination.termination_utils.generate_weekly_termination_report",
        # Security health check
        "verenigingen.utils.security.audit_logging.weekly_security_health_check",
        # Address maintenance
        "verenigingen.tasks.address_optimization.refresh_member_address_displays",
        # Expense history validation
        "verenigingen.services.volunteer.expense_history_batch_processor.validate_expense_history_integrity",
        # Financial history integrity (#425): fee_change_history and donor_history
        # had no periodic sweep at all, unlike payment_history (hourly, above) and
        # volunteer_expenses (weekly, above).
        "verenigingen.utils.financial_history_batch_processor.validate_fee_change_history_integrity",
        "verenigingen.utils.financial_history_batch_processor.validate_donor_history_integrity",
        # Session cleanup
        "verenigingen.utils.session_cleanup_enhanced.scheduled_session_cleanup",
        # Data retention (gated; dry-run unless explicitly enabled in settings)
        "verenigingen.verenigingen_payments.core.compliance.data_retention_policy.run_scheduled_retention_policies",
    ],
    # =========================================================================
    # MONTHLY TASKS
    # =========================================================================
    "monthly": [
        # Address data cleanup
        "verenigingen.tasks.address_optimization.cleanup_orphaned_address_data",
        # Expense history cleanup
        "verenigingen.services.volunteer.expense_history_batch_processor.cleanup_orphaned_expense_history",
    ],
    # =========================================================================
    # CRON JOBS - High frequency tasks
    # =========================================================================
    # NOTE: must be nested inside scheduler_events under the "cron" key — a
    # sibling module-level `cron` variable is not read by Frappe's sync_jobs.
    "cron": {
        # Financial history batch processing - safety-net sweep every 5 minutes.
        # Prompt updates now flow via RQ from the doc-event hooks; this cron
        # only catches anything the hook path missed. (Previously
        # "*/30 * * * * *" was parsed by croniter as a 6-field expression --
        # i.e. minutes {0,30} -- not "every 30 seconds" as intended, and
        # Frappe's scheduler tick is 240s anyway, so it never ran as often as
        # the comment claimed.)
        "*/5 * * * *": [
            "verenigingen.utils.financial_history_batch_processor.schedule_financial_history_processing"
        ],
        # MijnRood sync - poll remote DB for member changes every 15 minutes
        "*/15 * * * *": ["verenigingen.mijnrood_sync.tasks.run_mijnrood_sync"],
    },
}
