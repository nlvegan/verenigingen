/**
 * @fileoverview Contribution Amendment Request Controller
 * @description Manages membership fee and billing modifications with approval workflows
 *
 * Business Context:
 * Handles member requests for changes to their contribution amounts, billing
 * intervals, and payment schedules. Provides structured approval workflows
 * and impact analysis for membership fee modifications.
 *
 * Key Features:
 * - Multi-type amendment support (fee changes, billing intervals)
 * - Comprehensive approval workflow with role-based access
 * - Real-time impact preview for financial changes
 * - Automated effective date management
 * - Integration with dues schedule system
 *
 * Workflow Management:
 * - Draft → Pending Approval → Approved → Applied progression
 * - Role-based approval restrictions for financial oversight
 * - Automated validation for required fields and business rules
 * - Historical tracking of amendment decisions
 *
 * Financial Impact Analysis:
 * - Real-time calculation of payment changes
 * - Future billing schedule adjustments
 * - Impact visualization for informed decisions
 * - Integration with membership billing systems
 *
 * Amendment Types:
 * - Fee Change: Modify contribution amounts with impact analysis
 * - Billing Interval Change: Adjust payment frequency
 * - Custom amendments with extensible field visibility
 *
 * Security Features:
 * - Role-based action restrictions
 * - Approval audit trails
 * - Irreversible application controls
 * - Member consent tracking
 *
 * @author Verenigingen Development Team
 * @since 2024
 * @module ContributionAmendmentRequest
 * @requires frappe.ui.form, frappe.call
 */

frappe.ui.form.on('Contribution Amendment Request', {
	refresh(frm) {
		// Add custom buttons based on status
		add_amendment_buttons(frm);

		// Load impact preview
		if (frm.doc.amendment_type === 'Fee Change' && frm.doc.requested_amount) {
			load_impact_preview(frm);
		}

		// Set field visibility
		set_field_visibility(frm);

		if (frm.is_new()) {
			update_billing(frm);
		} else {
			show_billing(frm, frm.doc.__onload && frm.doc.__onload.billing);
		}
	},

	before_save(frm) {
		return ask_billing_frequency(frm);
	},

	requested_membership_type(frm) {
		update_billing(frm);
	},

	replacement_billing_frequency(frm) {
		update_billing(frm);
	},

	membership(frm) {
		update_billing(frm);
		if (frm.doc.membership) {
			// Load current membership details
			load_membership_details(frm);
		}
	},

	amendment_type(frm) {
		set_field_visibility(frm);
		update_billing(frm);
		if (frm.doc.amendment_type === 'Fee Change') {
			load_impact_preview(frm);
		}
	},

	requested_amount(frm) {
		update_billing(frm);
		if (frm.doc.amendment_type === 'Fee Change' && frm.doc.requested_amount) {
			load_impact_preview(frm);
		}
	},

	effective_date(frm) {
		if (frm.doc.amendment_type === 'Fee Change') {
			load_impact_preview(frm);
		}
	}
});

/** What this amendment, as it is in the form now, would bill and how often (#4933). */
async function get_billing(frm) {
	if (!frm.doc.membership || !frm.doc.amendment_type) {
		return null;
	}
	const r = await frappe.call({
		method: 'verenigingen.verenigingen.doctype.contribution_amendment_request.contribution_amendment_request.get_amendment_billing',
		args: { doc: JSON.stringify(frm.doc) }
	});
	return (r && r.message) || null;
}

async function update_billing(frm) {
	if (!['Draft', 'Pending Approval', 'Approved'].includes(frm.doc.status || 'Draft')) {
		return;
	}
	const asked = (frm.billing_request = (frm.billing_request || 0) + 1);
	const billing = await get_billing(frm);
	if (asked === frm.billing_request) {
		// not an older answer that came in later
		show_billing(frm, billing);
	}
}

function billing_question(billing) {
	return __('{0} is normally billed {1}, but this member is billed {2} now.', [
		billing.type,
		billing.usual,
		billing.present
	]);
}

/** For staff: what the type normally has, if this amendment bills at another frequency, and what it bills. */
function billing_text(billing) {
	const billed = __('Will be billed: {0}', [billing.billed]);
	if (billing.ask) {
		return `${billing_question(billing)} ${billed}`;
	}
	return billing.unusual ? `${__('{0} is normally billed {1}.', [billing.type, billing.usual])} ${billed}` : billed;
}

function show_billing(frm, billing) {
	frm.billing = billing;
	frm.set_df_property('requested_amount', 'description', billing ? __('Will be billed: {0}', [billing.billed]) : '');
	frm.set_intro('');
	if (billing && (billing.ask || billing.unusual)) {
		frm.set_intro(frappe.utils.escape_html(billing_text(billing)), 'orange');
	}
}

/** Ask how often the amount is billed if the new type is normally billed at another frequency. */
async function ask_billing_frequency(frm) {
	if (!['Draft', 'Pending Approval'].includes(frm.doc.status || 'Draft')) {
		return;
	}
	const billing = await get_billing(frm);
	if (!billing || !billing.ask) {
		return;
	}
	const answer = await choose_frequency(billing);
	if (!answer) {
		frappe.validated = false;
		return;
	}
	// "Custom" is not in the field: empty keeps the frequency that the member has
	await frm.set_value('replacement_billing_frequency', answer === 'Custom' ? '' : answer);
}

function choose_frequency(billing) {
	return new Promise((resolve) => {
		const dialog = new frappe.ui.Dialog({
			title: __('How often is this amount billed?'),
			fields: [
				{
					fieldname: 'question',
					fieldtype: 'HTML',
					options: `<p>${frappe.utils.escape_html(billing_question(billing))}</p>`
				},
				{
					fieldname: 'frequency',
					fieldtype: 'Select',
					reqd: 1,
					label: __('Bill {0}', [billing.amount]),
					options: [{ value: '', label: '' }].concat(
						billing.options.map((option) => ({
							value: option.value,
							label: `${billing.amount} ${option.label}`
						}))
					)
				}
			],
			primary_action_label: __('Save'),
			primary_action({ frequency }) {
				resolve(frequency);
				dialog.hide();
			}
		});
		dialog.onhide = () => resolve(null); // no effect after an answer
		dialog.show();
	});
}

function add_amendment_buttons(frm) {
	if (frm.doc.status === 'Pending Approval') {
		// Add approval buttons for authorized users
		if (frappe.user.has_role(['System Manager'])) {
			frm.add_custom_button(
				__('Approve'),
				() => {
					approve_amendment(frm);
				},
				__('Actions')
			).addClass('btn-success');

			frm.add_custom_button(
				__('Reject'),
				() => {
					reject_amendment(frm);
				},
				__('Actions')
			).addClass('btn-danger');
		}
	}

	if (frm.doc.status === 'Approved') {
		// Add apply button for system managers
		if (frappe.user.has_role(['System Manager'])) {
			frm.add_custom_button(__('Apply Amendment'), () => {
				apply_amendment(frm);
			}).addClass('btn-primary');
		}

		// Show apply info
		if (frm.doc.effective_date) {
			const today = frappe.datetime.get_today();
			if (frm.doc.effective_date <= today) {
				frm.dashboard.add_comment(__('This amendment is ready to be applied'), 'blue');
			} else {
				frm.dashboard.add_comment(
					__('This amendment will be applied on {0}', [frappe.datetime.str_to_user(frm.doc.effective_date)]),
					'orange'
				);
			}
		}
	}

	if (frm.doc.status === 'Draft') {
		frm.add_custom_button(__('Submit for Approval'), () => {
			submit_for_approval(frm);
		}).addClass('btn-warning');

		frm.add_custom_button(__('Preview Impact'), () => {
			preview_amendment_impact(frm);
		});
	}
}

function set_field_visibility(frm) {
	// Show/hide fields based on amendment type
	const is_fee_change = frm.doc.amendment_type === 'Fee Change';
	const is_type_change = frm.doc.amendment_type === 'Membership Type Change';
	const is_billing_change = frm.doc.amendment_type === 'Billing Interval Change';

	frm.toggle_display('requested_amount', is_fee_change || is_type_change);
	frm.toggle_display('new_billing_interval', is_billing_change);
	frm.toggle_display('impact_preview', is_fee_change);
}

function load_membership_details(frm) {
	if (!frm.doc.membership) {
		return;
	}

	frappe.call({
		method: 'frappe.client.get',
		args: {
			doctype: 'Membership',
			name: frm.doc.membership
		},
		callback(r) {
			if (r.message) {
				const membership = r.message;

				// Set member details
				frm.set_value('member', membership.member);

				// Subscription system removed - using dues schedule system

				// Set current amount
				frappe.call({
					method: 'run_doc_method',
					args: {
						docs: JSON.stringify(membership),
						method: 'get_billing_amount'
					},
					callback(amount_result) {
						if (amount_result.message) {
							frm.set_value('current_amount', amount_result.message);
						}
					}
				});
			}
		}
	});
}

// Subscription loading functions removed - using dues schedule system

function load_impact_preview(frm) {
	if (!frm.doc.membership || frm.doc.amendment_type !== 'Fee Change') {
		return;
	}

	frappe.call({
		method: 'get_impact_preview',
		doc: frm.doc,
		callback(r) {
			if (r.message && r.message.html) {
				frm.fields_dict.impact_preview.$wrapper.html(r.message.html);
			}
		}
	});
}

function approve_amendment(frm) {
	const what = frm.billing ? billing_text(frm.billing) : '';
	frappe.prompt(
		[
			{
				fieldname: 'billing',
				fieldtype: 'HTML',
				options: `<p>${frappe.utils.escape_html(what)}</p>`
			},
			{
				label: __('Approval Notes'),
				fieldname: 'approval_notes',
				fieldtype: 'Small Text',
				description: __('Optional notes about the approval')
			}
		],
		(values) => {
			frappe.call({
				method: 'approve_amendment',
				doc: frm.doc,
				args: {
					approval_notes: values.approval_notes
				},
				callback(r) {
					if (!r.exc) {
						frm.reload_doc();
					}
				}
			});
		},
		__('Approve Amendment'),
		__('Approve')
	);
}

function reject_amendment(frm) {
	frappe.prompt(
		[
			{
				label: __('Rejection Reason'),
				fieldname: 'rejection_reason',
				fieldtype: 'Small Text',
				reqd: 1,
				description: __('Please provide a reason for rejection')
			}
		],
		(values) => {
			frappe.call({
				method: 'reject_amendment',
				doc: frm.doc,
				args: {
					rejection_reason: values.rejection_reason
				},
				callback(r) {
					if (!r.exc) {
						frm.reload_doc();
					}
				}
			});
		},
		__('Reject Amendment'),
		__('Reject')
	);
}

function apply_amendment(frm) {
	frappe.confirm(__('Are you sure you want to apply this amendment? This action cannot be undone.'), () => {
		frappe.call({
			method: 'apply_amendment',
			doc: frm.doc,
			callback(r) {
				if (!r.exc && r.message) {
					const response = r.message;

					// Handle different response types
					if (response.status === 'success') {
						frm.reload_doc();
						frappe.show_alert({
							message: __('Amendment applied successfully'),
							indicator: 'green'
						});
					} else if (response.status === 'cancelled') {
						// The membership has ended; the reason is shown via msgprint in Python
						frm.reload_doc();
					} else if (response.status === 'warning') {
						// Warning is already shown via msgprint in Python
						// Just show a brief alert as well
						frappe.show_alert({
							message: __('Amendment is scheduled for future application'),
							indicator: 'orange'
						});
					} else if (response.status === 'error') {
						// Error message is already shown via msgprint in Python
						frappe.show_alert({
							message: __('Amendment application failed'),
							indicator: 'red'
						});
					}
				} else if (!r.exc) {
					// Fallback for old-style responses
					frm.reload_doc();
					frappe.show_alert({
						message: __('Amendment applied successfully'),
						indicator: 'green'
					});
				}
			}
		});
	});
}

function submit_for_approval(frm) {
	// Validate required fields
	if (!frm.doc.reason) {
		frappe.msgprint(__('Please provide a reason for the amendment'));
		return;
	}

	if (frm.doc.amendment_type === 'Fee Change' && !frm.doc.requested_amount) {
		frappe.msgprint(__('Please specify the requested amount'));
		return;
	}

	frappe.confirm(__('Submit this amendment for approval?'), () => {
		frm.set_value('status', 'Pending Approval');
		frm.save();
	});
}

function preview_amendment_impact(frm) {
	if (frm.doc.amendment_type !== 'Fee Change') {
		frappe.msgprint(__('Impact preview is only available for fee changes'));
		return;
	}

	frappe.call({
		method: 'get_impact_preview',
		doc: frm.doc,
		callback(r) {
			if (r.message && r.message.html) {
				frappe.msgprint({
					title: __('Amendment Impact Preview'),
					message: r.message.html,
					wide: true
				});
			}
		}
	});
}
