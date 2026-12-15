"""Stop the stock amendment mails printing a hard-coded "Verenigingen" (#4150).
The three stock templates read `company_name`, which no caller passes, so the literal always printed.
The fixture now reads `organization_name` (the EmailService default context, resolved by
get_association_name). The seeder only CREATES missing templates (#1984), so existing sites keep the old
rows. A row whose response_html still equals EXACTLY the old stock text is rewritten with the same
replacements the fixture got; an edited row is left alone. Idempotent: after the first run nothing matches.
"""
import frappe

OLD_STOCK = {
    'amendment_rejected': '<div class="email-container">\n    <div class="email-header-warning">\n        <h2 class="email-title">⚠️ Amendment Request Rejected</h2>\n        <p class="email-subtitle">{{ company_name|default(\'Verenigingen\', true) }}</p>\n    </div>\n    \n    <div class="email-content">\n        <p>Dear {{ member_name|e }},</p>\n        \n        <p>Your membership amendment request has been reviewed and unfortunately has been rejected.</p>\n        \n        <div class="email-content-box">\n            <h4 style="margin-top: 0;">Request Details:</h4>\n            <table class="email-data-table">\n                <tr>\n                    <td><strong>Amendment ID:</strong></td>\n                    <td>{{ amendment_id|e }}</td>\n                </tr>\n                <tr>\n                    <td><strong>Type:</strong></td>\n                    <td>{{ amendment_type|e }}</td>\n                </tr>\n                {% if requested_amount %}\n                <tr>\n                    <td><strong>Requested Amount:</strong></td>\n                    <td>{{ requested_amount|e }}</td>\n                </tr>\n                {% endif %}\n            </table>\n        </div>\n        \n        <div class="email-alert-warning">\n            <strong>Rejection Reason:</strong>\n            <p style="margin: 10px 0 0 0;">{{ rejection_reason|e }}</p>\n        </div>\n        \n        <div class="email-alert-info">\n            <strong>What This Means:</strong> Your current membership terms remain unchanged. No modifications have been made to your account.\n        </div>\n        \n        <p>If you have questions about this decision or would like to discuss alternative options, please contact the membership team.</p>\n        \n        <div style="text-align: center; margin: 30px 0;">\n            <a href="{{ portal_link|default(\'#\', true) }}" class="email-btn-secondary">View Your Membership</a>\n        </div>\n        \n        <p>We\'re here to help and appreciate your understanding.</p>\n        \n        <hr style="margin: 20px 0; border: none; border-top: 1px solid #e9ecef;">\n        <div class="email-footer">\n            Best regards,<br>\n            {{ company_name|default(\'Verenigingen\', true) }} Membership Team<br>\n            <br>\n            This is an automated message. Please do not reply to this email.<br>\n            © {{ current_year }} {{ company_name|default(\'Verenigingen\', true) }}. All rights reserved.\n        </div>\n    </div>\n</div>',
    'amendment_approved': '<div class="email-container">\n    <div class="email-header-success">\n        <h2 class="email-title">✅ Amendment Request Approved</h2>\n        <p class="email-subtitle">{{ company_name|default(\'Verenigingen\', true) }}</p>\n    </div>\n    \n    <div class="email-content">\n        <p>Dear {{ member_name|e }},</p>\n        \n        <p>Great news! Your membership amendment request has been reviewed and approved.</p>\n        \n        <div class="email-content-box">\n            <h4 style="margin-top: 0;">Request Details:</h4>\n            <table class="email-data-table">\n                <tr>\n                    <td><strong>Amendment ID:</strong></td>\n                    <td>{{ amendment_id|e }}</td>\n                </tr>\n                <tr>\n                    <td><strong>Type:</strong></td>\n                    <td>{{ amendment_type|e }}</td>\n                </tr>\n                {% if new_amount %}\n                <tr>\n                    <td><strong>New Amount:</strong></td>\n                    <td>{{ new_amount|e }}</td>\n                </tr>\n                {% endif %}\n                {% if effective_date %}\n                <tr>\n                    <td><strong>Effective Date:</strong></td>\n                    <td>{{ effective_date|e }}</td>\n                </tr>\n                {% endif %}\n            </table>\n        </div>\n        \n        <div class="email-alert-info">\n            <strong>What Happens Next:</strong>\n            <p style="margin: 10px 0 0 0;">Your membership terms will be updated according to the approved changes. If a new payment amount was approved, it will take effect from the specified date.</p>\n        </div>\n        \n        {% if approval_notes %}\n        <div class="email-content-box">\n            <strong>Notes from the Membership Team:</strong>\n            <p style="margin: 10px 0 0 0;">{{ approval_notes|e }}</p>\n        </div>\n        {% endif %}\n        \n        <div style="text-align: center; margin: 30px 0;">\n            <a href="{{ portal_link|default(\'#\', true) }}" class="email-btn-primary">View Your Membership</a>\n        </div>\n        \n        <p>Thank you for being a valued member of our community!</p>\n        \n        <hr style="margin: 20px 0; border: none; border-top: 1px solid #e9ecef;">\n        <div class="email-footer">\n            Best regards,<br>\n            {{ company_name|default(\'Verenigingen\', true) }} Membership Team<br>\n            <br>\n            This is an automated message. Please do not reply to this email.<br>\n            © {{ current_year }} {{ company_name|default(\'Verenigingen\', true) }}. All rights reserved.\n        </div>\n    </div>\n</div>',
    'mollie_sync_failed': '<div class="email-container">\n    <div class="email-header-danger">\n        <h2 class="email-title">⚠️ Mollie Sync Failure Alert</h2>\n        <p class="email-subtitle">System Administration</p>\n    </div>\n    \n    <div class="email-content">\n        <p>Dear Administrator,</p>\n        \n        <p>A Mollie subscription sync operation has failed and requires your immediate attention.</p>\n        \n        <div class="email-content-box">\n            <h4 style="margin-top: 0;">Amendment Details:</h4>\n            <table class="email-data-table">\n                <tr>\n                    <td><strong>Amendment:</strong></td>\n                    <td>{{ amendment_id|e }}</td>\n                </tr>\n                <tr>\n                    <td><strong>Type:</strong></td>\n                    <td>{{ amendment_type|e }}</td>\n                </tr>\n                <tr>\n                    <td><strong>Member:</strong></td>\n                    <td>{{ member_name|e }} ({{ member_id|e }})</td>\n                </tr>\n                {% if requested_amount %}\n                <tr>\n                    <td><strong>Requested Amount:</strong></td>\n                    <td>{{ requested_amount|e }}</td>\n                </tr>\n                {% endif %}\n            </table>\n        </div>\n        \n        <div class="email-alert-warning">\n            <h4 style="margin-top: 0;">Error Details:</h4>\n            <p><code style="background-color: #f4f4f4; padding: 2px 6px; border-radius: 3px;">{{ error_message|e }}</code></p>\n        </div>\n        \n        <div class="email-content-box">\n            <strong>Action Required:</strong>\n            <ul style="margin: 10px 0;">\n                <li>Review the amendment request details</li>\n                <li>Check Mollie dashboard for any related issues</li>\n                <li>Manually sync the subscription if necessary</li>\n                <li>Verify member\'s payment status</li>\n            </ul>\n        </div>\n        \n        <div style="text-align: center; margin: 30px 0;">\n            <a href="{{ amendment_link|e }}" class="email-btn-primary">View Amendment Request</a>\n        </div>\n        \n        <p><strong>Next Steps:</strong></p>\n        <ol>\n            <li>Click the button above to access the amendment request</li>\n            <li>Review the error details and member information</li>\n            <li>Take appropriate action to resolve the sync issue</li>\n            <li>Consider contacting Mollie support if the issue persists</li>\n        </ol>\n        \n        <hr style="margin: 20px 0; border: none; border-top: 1px solid #e9ecef;">\n        <div class="email-footer">\n            This is an automated administrator alert.<br>\n            Timestamp: {{ timestamp|e }}<br>\n            System: {{ company_name|default(\'Verenigingen\', true) }} Management Platform\n        </div>\n    </div>\n</div>',
}

# (old, new) fragments, the same four rewrites the shipped fixture received.
REWRITES = (
    (
        "<p class=\"email-subtitle\">{{ company_name|default('Verenigingen', true) }}</p>",
        "{% if organization_name %}<p class=\"email-subtitle\">{{ organization_name|e }}</p>{% endif %}",
    ),
    (
        "{{ company_name|default('Verenigingen', true) }} Membership Team",
        "{% if organization_name %}{{ organization_name|e }} {% endif %}Membership Team",
    ),
    (
        "\u00a9 {{ current_year }} {{ company_name|default('Verenigingen', true) }}. All rights reserved.",
        "\u00a9 {{ current_year }}{% if organization_name %} {{ organization_name|e }}{% endif %}. All rights reserved.",
    ),
    (
        "System: {{ company_name|default('Verenigingen', true) }} Management Platform",
        "System:{% if organization_name %} {{ organization_name|e }}{% endif %} Management Platform",
    ),
)


def _rewritten(old):
    new = old
    for before, after in REWRITES:
        new = new.replace(before, after)
    return new


def execute():
    from verenigingen.services.communication.email_service import invalidate_template_cache

    for name, old in OLD_STOCK.items():
        if frappe.db.get_value("Email Template", name, "response_html") != old:
            continue
        # response_html only: subject and `modified` bookkeeping of an untouched row stay as they were
        frappe.db.set_value(
            "Email Template", name, "response_html", _rewritten(old), update_modified=False
        )
        invalidate_template_cache(name)
