/**
 * @fileoverview Member termination utilities with comprehensive impact assessment
 *
 * Provides sophisticated termination management capabilities for Member DocType,
 * including detailed impact assessment, automated cleanup coordination, and
 * comprehensive termination request processing. This module handles the complex
 * business logic around membership termination while ensuring data integrity.
 *
 * Key Features:
 * - Comprehensive termination impact assessment
 * - Interactive termination request creation
 * - Automated cleanup coordination (SEPA, board roles, memberships)
 * - Disciplinary action support with appeal processes
 * - Termination history tracking and visualization
 * - Dues schedule cancellation integration
 * - Outstanding invoice processing coordination
 *
 * Termination Types:
 * - Voluntary terminations (member-initiated)
 * - Non-payment terminations (administrative)
 * - Deceased member processing
 * - Disciplinary actions (policy violations, expulsions)
 * - Appeal deadline management for disciplinary cases
 *
 * Business Context:
 * Critical for managing the complex process of membership termination while
 * maintaining data integrity across all related systems. Ensures proper
 * cleanup of financial obligations, chapter relationships, and system access
 * while providing audit trails for compliance and governance requirements.
 *
 * Integration:
 * - Works with Membership Termination Request DocType
 * - Coordinates with SEPA mandate deactivation
 * - Integrates with board position management
 * - Handles dues schedule cancellations
 * - Processes outstanding invoice workflows
 * - Manages chapter membership cleanup
 *
 * @author Verenigingen Development Team
 * @version 2.3.0
 * @since 2024-08-20
 */

// Termination-related utility functions for Member doctype
// Updated to use the Membership Dues Schedule system.

function show_termination_dialog(member_id, member_name) {
	get_termination_impact(member_id, (impact_data) => {
		const dialog = new frappe.ui.Dialog({
			title: __('Terminate Membership for {0}', [member_name]),
			size: 'extra-large',
			fields: [
				{
					fieldtype: 'HTML',
					options: generate_impact_assessment_html(impact_data)
				},
				{
					fieldtype: 'Section Break',
					label: __('Termination Details')
				},
				{
					fieldname: 'termination_type',
					fieldtype: 'Select',
					label: __('Termination Type'),
					options:
						'Voluntary\nNon-payment\nDeceased\n--- Disciplinary ---\nPolicy Violation\nDisciplinary Action\nExpulsion',
					reqd: 1,
					onchange() {
						update_termination_dialog_fields(dialog);
					}
				},
				{
					fieldname: 'termination_reason',
					fieldtype: 'Text Editor',
					label: __('Termination Reason'),
					reqd: 1
				},
				{
					fieldname: 'member_request_date',
					fieldtype: 'Date',
					label: __('Member Request Date'),
					description: __(
						'Date when member indicated they want to leave (for voluntary/deceased terminations)'
					),
					depends_on: 'eval:["Voluntary", "Deceased"].includes(doc.termination_type)'
				},
				{
					fieldname: 'apply_grace_period',
					fieldtype: 'Check',
					label: __('Apply 30-day Grace Period'),
					default: 0,
					depends_on: 'eval:["Voluntary", "Deceased"].includes(doc.termination_type)'
				},
				{
					fieldname: 'termination_date',
					fieldtype: 'Date',
					label: __('Termination Date'),
					description: __('Date when membership ends'),
					default: frappe.datetime.get_today(),
					reqd: 1
				},
				{
					fieldtype: 'Section Break',
					label: __('Actions to Take')
				},
				{
					fieldname: 'cancel_sepa_mandates',
					fieldtype: 'Check',
					label: __('Cancel SEPA Mandates'),
					default: 1, // also for a mandate that is added before the termination is carried out
					description: mandate_description(impact_data)
				},
				{
					fieldname: 'end_board_positions',
					fieldtype: 'Check',
					label: __('End Board Positions'),
					default: impact_data.board_positions > 0 ? 1 : 0,
					description:
						impact_data.board_positions > 0
							? __('Will end {0} active board position(s)', [impact_data.board_positions])
							: __('No active board positions found')
				},
				{
					fieldname: 'cancel_memberships_and_subscriptions',
					fieldtype: 'Check',
					label: __('Cancel Memberships & Dues Schedules'),
					default: impact_data.active_memberships > 0 || (impact_data.active_dues_schedules || 0) > 0 ? 1 : 0,
					description: (() => {
						const memberships = impact_data.active_memberships || 0;
						const schedules = impact_data.active_dues_schedules || 0;

						if (memberships > 0 && schedules > 0) {
							return __('Will cancel {0} membership(s) and {1} dues schedule(s)', [
								memberships,
								schedules
							]);
						} else if (memberships > 0) {
							return __('Will cancel {0} membership(s)', [memberships]);
						} else if (schedules > 0) {
							return __('Will cancel {0} dues schedule(s)', [schedules]);
						} else {
							return __('No active memberships or dues schedules found');
						}
					})()
				},
				{
					fieldname: 'process_invoices',
					fieldtype: 'Check',
					label: __('Annotate Outstanding Invoices'),
					default: impact_data.outstanding_invoices > 0 ? 1 : 0,
					description:
						impact_data.outstanding_invoices > 0
							? __('Will add termination note to {0} outstanding invoice(s)', [
									impact_data.outstanding_invoices
								])
							: __('No outstanding invoices found')
				},
				{
					fieldname: 'cancel_outstanding_invoices',
					fieldtype: 'Check',
					label: __('Cancel Outstanding Invoices'),
					default: 0, // open dues invoices stay open unless staff tick this (#5046)
					description:
						impact_data.cancellable_invoices > 0
							? __(
									'Not ticked: open dues invoices stay open. ⚠️ Ticked: {0} open dues invoice(s) are cancelled - cannot be undone; {1} other outstanding invoice(s) are left for you to handle. A termination request always cancels open dues invoices for periods that start after the termination date.',
									[
										impact_data.cancellable_invoices,
										Math.max(0, impact_data.outstanding_invoices - impact_data.cancellable_invoices)
									]
								)
							: __('No open dues invoices to cancel')
				},
				{
					fieldtype: 'Section Break',
					label: __('Disciplinary Actions'),
					depends_on:
						'eval:["Policy Violation", "Disciplinary Action", "Expulsion"].includes(doc.termination_type)'
				},
				{
					fieldname: 'appeal_deadline',
					fieldtype: 'Date',
					label: __('Appeal Deadline'),
					default: frappe.datetime.add_days(frappe.datetime.get_today(), 30),
					description: __('Last date for filing appeals'),
					depends_on:
						'eval:["Policy Violation", "Disciplinary Action", "Expulsion"].includes(doc.termination_type)'
				},
				{
					fieldname: 'disciplinary_documentation',
					fieldtype: 'Small Text',
					label: __('Disciplinary Documentation'),
					description: __('Reference to supporting documentation'),
					depends_on:
						'eval:["Policy Violation", "Disciplinary Action", "Expulsion"].includes(doc.termination_type)'
				}
			],
			primary_action_label: __('Create Termination Request'),
			primary_action(values) {
				create_termination_request_v2(member_id, member_name, values, dialog, impact_data);
			}
		});

		dialog.show();
	});
}

// The checkbox is only about SEPA mandates of the association. The Mollie subscription is cancelled
// whatever is ticked, by a job after the termination (#4861).
function mandate_description(impact_data) {
	const parts = [
		impact_data.sepa_mandates > 0
			? __('Will cancel {0} SEPA mandate(s)', [impact_data.sepa_mandates])
			: __('No SEPA mandates found')
	];
	if (impact_data.mollie_subscriptions > 0) {
		parts.push(
			__(
				'This member has a Mollie subscription. It is always cancelled, shortly after the termination has been carried out. Donation subscriptions are not cancelled.'
			)
		);
	}
	if (impact_data.mollie_mandates > 0) {
		parts.push(__('The Mollie mandate is not revoked.'));
	}
	return parts.join('<br>');
}

function update_termination_dialog_fields(dialog) {
	// The depends_on expressions in field definitions handle visibility automatically
	// Just refresh the dialog to update field visibility
	dialog.refresh();
}

function create_termination_request_v2(member_id, member_name, values, dialog, impact_data) {
	const termination_data = {
		doctype: 'Membership Termination Request',
		member: member_id,
		member_name,
		termination_type: values.termination_type,
		termination_reason: values.termination_reason,
		termination_date: values.termination_date,
		member_request_date: values.member_request_date,
		apply_grace_period: values.apply_grace_period,
		cancel_sepa_mandates: values.cancel_sepa_mandates ? 1 : 0, // without a value the server fills in 1
		end_board_positions: values.end_board_positions,
		cancel_memberships: values.cancel_memberships_and_subscriptions,
		process_invoices: values.process_invoices,
		cancel_outstanding_invoices: values.cancel_outstanding_invoices,
		cancel_dues_schedules: values.cancel_memberships_and_subscriptions
	};

	// Add disciplinary fields if applicable
	const disciplinary_types = ['Policy Violation', 'Disciplinary Action', 'Expulsion'];
	const is_disciplinary = disciplinary_types.includes(values.termination_type);

	if (is_disciplinary) {
		if (values.appeal_deadline) {
			termination_data.appeal_deadline = values.appeal_deadline;
		}
		if (values.disciplinary_documentation) {
			termination_data.disciplinary_documentation = values.disciplinary_documentation;
		}
	}

	const confirmation_msg = create_confirmation_message(values, impact_data);

	frappe.confirm(confirmation_msg, () => {
		frappe.call({
			method: 'frappe.client.insert',
			args: {
				doc: termination_data
			},
			callback(r) {
				if (r.message) {
					dialog.hide();
					frappe.set_route('Form', 'Membership Termination Request', r.message.name);
					frappe.show_alert(
						{
							message: __('Termination request created successfully'),
							indicator: 'green'
						},
						5
					);
				}
			}
		});
	});
}

function create_confirmation_message(values, impact_data) {
	let msg = __('Are you sure you want to terminate membership for {0}?', [values.member_name || 'this member']);

	msg += `<br><br><strong>${__('Termination Details:')}</strong><br>`;
	msg += `${__('Type: {0}', [values.termination_type])}<br>`;
	msg += `${__('Date: {0}', [frappe.datetime.str_to_user(values.execution_date)])}<br>`;

	if (values.termination_reason) {
		msg += `${__('Reason: {0}', [`${values.termination_reason.substring(0, 100)}...`])}<br>`;
	}

	msg += `<br><strong>${__('Actions to be taken:')}</strong><br>`;

	const actions = [];
	if (impact_data.mollie_subscriptions > 0) {
		actions.push(__('Cancel the Mollie subscription for the dues (always)'));
	}
	if (values.cancel_sepa_mandates) {
		actions.push(__('Cancel SEPA mandates'));
	}
	if (values.end_board_positions) {
		actions.push(__('End board positions'));
	}
	if (values.cancel_memberships_and_subscriptions) {
		actions.push(__('Cancel memberships and dues schedules'));
	}
	if (values.process_invoices) {
		actions.push(__('Annotate outstanding invoices'));
	}
	if (values.cancel_outstanding_invoices) {
		actions.push(__('⚠️ Cancel outstanding invoices'));
	} else {
		// These go without a tick too. Both are ISO dates, so they compare as text.
		const later = (impact_data.cancellable_invoice_starts || []).filter((start) => start > values.termination_date);
		if (later.length > 0) {
			actions.push(
				__('⚠️ Cancel {0} open dues invoice(s) for periods that start after the termination date', [
					later.length
				])
			);
		}
	}

	if (actions.length > 0) {
		msg += `• ${actions.join('<br>• ')}`;
	} else {
		msg += __('No automatic actions selected');
	}

	return msg;
}

function show_termination_history(member_id) {
	frappe.call({
		method: 'verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request.get_member_termination_history',
		args: {
			member: member_id
		},
		callback(r) {
			if (r.message) {
				display_termination_history_dialog(r.message);
			} else {
				frappe.msgprint(__('No termination history found for this member.'));
			}
		}
	});
}

function display_termination_history_dialog(termination_records) {
	let html = '<div class="termination-history">';
	html += `<h5>${__('Termination History')}</h5>`;

	if (termination_records.length === 0) {
		html += `<p>${__('No termination requests found.')}</p>`;
	} else {
		html += '<div class="table-responsive">';
		html += '<table class="table table-bordered">';
		html += `<thead><tr><th>${__('Date')}</th><th>${__('Type')}</th><th>${__('Status')}</th><th>${__('Action')}</th></tr></thead>`;
		html += '<tbody>';

		termination_records.forEach((record) => {
			const status_color = {
				Draft: 'gray',
				'Pending Approval': 'orange',
				Approved: 'green',
				Rejected: 'red',
				Executed: 'blue',
				Cancelled: 'red'
			};

			const type_color = ['Policy Violation', 'Disciplinary Action', 'Expulsion'].includes(
				record.termination_type
			)
				? 'red'
				: 'blue';

			html += `<tr>
                <td>${frappe.datetime.str_to_user(record.creation)}</td>
                <td><span style="color: ${type_color};">${record.termination_type}</span></td>
                <td><span style="color: ${status_color[record.status] || 'gray'};">${record.status}</span></td>
                <td><a href="/app/membership-termination-request/${record.name}">${__('View')}</a></td>
            </tr>`;
		});

		html += '</tbody></table>';
		html += '</div>';
	}

	html += '</div>';

	const dialog = new frappe.ui.Dialog({
		title: __('Termination History'),
		size: 'large',
		fields: [
			{
				fieldtype: 'HTML',
				options: html
			}
		]
	});

	dialog.show();
}

function generate_impact_assessment_html(impact_data) {
	let html =
		'<div class="impact-assessment" style="background: #f8f9fa; padding: 15px; border-radius: 5px; margin: 10px 0;">';
	html += '<h5 style="margin: 0 0 15px 0; color: #495057;">📊 Termination Impact Assessment</h5>';

	const impacts = [
		{ label: 'SEPA Mandates', count: impact_data.sepa_mandates, icon: '💳' },
		{ label: 'Mollie Subscriptions', count: impact_data.mollie_subscriptions || 0, icon: '🔵' },
		{
			label: 'Active Memberships',
			count: impact_data.active_memberships,
			icon: '📝'
		},
		{
			label: 'Board Positions',
			count: impact_data.board_positions,
			icon: '👔'
		},
		{
			label: 'Outstanding Invoices',
			count: impact_data.outstanding_invoices,
			icon: '💰'
		},
		{
			label: 'Active Dues Schedules',
			count: impact_data.active_dues_schedules || 0,
			icon: '🔄'
		},
		{
			label: 'Volunteer Records',
			count: impact_data.volunteer_records || 0,
			icon: '🤝'
		},
		{
			label: 'Pending Volunteer Expenses',
			count: impact_data.pending_volunteer_expenses || 0,
			icon: '💸'
		},
		{
			label: 'Employee Records',
			count: impact_data.employee_records || 0,
			icon: '👥'
		},
		{
			label: 'User Account',
			count: impact_data.user_account ? 1 : 0,
			icon: '👤'
		}
	];

	html += '<div class="row">';

	impacts.forEach((impact) => {
		const color = impact.count > 0 ? '#dc3545' : '#28a745';
		html += '<div class="col-md-6 col-lg-4" style="margin-bottom: 10px;">';
		html += `<div style="padding: 8px; border-left: 3px solid ${color}; background: white; border-radius: 3px;">`;
		html += `<span style="font-size: 14px;">${impact.icon} <strong>${impact.label}:</strong> ${impact.count}</span>`;
		html += '</div></div>';
	});

	html += '</div>';

	if (!impact_data.customer_linked) {
		html +=
			'<div style="background: #fff3cd; padding: 8px; margin-top: 10px; border-radius: 3px; font-size: 13px;">';
		html += '⚠️ <strong>Note:</strong> No customer account linked - some system updates may not apply.';
		html += '</div>';
	}

	html += '</div>';
	return html;
}

function get_termination_impact(member_id, callback) {
	frappe.call({
		method: 'verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request.get_termination_impact_preview',
		args: {
			member: member_id
		},
		callback(r) {
			if (r.message && callback) {
				callback(r.message);
			}
		}
	});
}

// Export functions for use in member.js
window.TerminationUtils = {
	show_termination_dialog,
	show_termination_history,
	get_termination_impact
};
