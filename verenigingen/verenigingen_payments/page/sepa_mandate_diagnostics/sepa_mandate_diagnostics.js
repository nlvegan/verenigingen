frappe.pages['sepa_mandate_diagnostics'].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __('SEPA Mandate Diagnostics'),
		single_column: true
	});

	// Add refresh button
	page.add_inner_button(__('Refresh'), () => {
		load_diagnostics(page);
	});

	// Initial load
	load_diagnostics(page);
};

// Server text is rendered into HTML strings below, so every interpolated value goes through sepa_diag_esc()
// (#2586). Handlers receive ids through data attributes: escaped text inside onclick="fn('...')"
// is decoded back to ' by the browser before the handler runs, so escaping alone cannot protect it.
function sepa_diag_esc(value) {
	return frappe.utils.escape_html(value == null ? '' : String(value));
}

// Problems that Fix cannot repair: a mandate needs the member's consent, and only a person can say which
// bank account is right (#4858). They get a link to the member instead of a button.
function sepa_diag_by_hand(issue_type) {
	return ['sepa_selected_no_mandate', 'mandate_member_data_mismatch'].includes(issue_type);
}

// Frappe shows what the server said, if it said anything.
function sepa_diag_fix_stopped() {
	frappe.show_alert({
		message: __('The fix stopped with an error. Refresh the page to see what is left.'),
		indicator: 'red'
	});
}

function load_diagnostics(page) {
	// Show loading indicator
	$(page.body).html(
		`<div class="text-center margin-top"><p class="text-muted">${__('Loading diagnostics...')}</p></div>`
	);

	// Fetch diagnostic data
	frappe.call({
		method: 'verenigingen.verenigingen_payments.page.sepa_mandate_diagnostics.sepa_mandate_diagnostics.get_mandate_issues',
		callback(r) {
			if (r.message) {
				render_diagnostics(page, r.message);
			}
		}
	});
}

function render_diagnostics(page, data) {
	const { issues, summary } = data;

	// Build summary card
	let html = `
		<div class="frappe-card margin-bottom">
			<div class="frappe-card-head">
				<strong>${__('Summary')}</strong>
			</div>
			<div class="frappe-card-body">
				<div class="row">
					<div class="col-md-4">
						<div class="text-center">
							<h2 class="${summary.total_issues > 0 ? 'text-danger' : 'text-success'}">${sepa_diag_esc(summary.total_issues)}</h2>
							<p class="text-muted">${__('Total Issues')}</p>
						</div>
					</div>
					<div class="col-md-4">
						<div class="text-center">
							<h2>${sepa_diag_esc(summary.unique_members)}</h2>
							<p class="text-muted">${__('Affected Members')}</p>
						</div>
					</div>
					<div class="col-md-4">
						<div class="text-center">
							<p class="text-muted">${__('Last Checked')}</p>
							<p><small>${sepa_diag_esc(frappe.datetime.str_to_user(summary.last_checked))}</small></p>
						</div>
					</div>
				</div>
			</div>
		</div>
	`;

	// Build issue cards
	Object.keys(issues).forEach((issue_key) => {
		const issue = issues[issue_key];
		const severity_class =
			issue.severity === 'critical'
				? 'danger'
				: issue.severity === 'high'
					? 'orange'
					: issue.severity === 'medium'
						? 'warning'
						: 'info';

		html += `
			<div class="frappe-card margin-bottom">
				<div class="frappe-card-head" data-toggle="collapse" data-target="#${sepa_diag_esc(issue_key)}" style="cursor: pointer;">
					<span class="indicator ${severity_class}">${sepa_diag_esc(issue.title)}</span>
					<span class="badge badge-${severity_class} pull-right">${sepa_diag_esc(issue.count)}</span>
				</div>
				<div class="frappe-card-body">
					<p class="text-muted">${sepa_diag_esc(issue.description)}</p>
					${
						issue.count > 0 && !sepa_diag_by_hand(issue_key)
							? `
						<button class="btn btn-sm btn-primary" data-issue-key="${sepa_diag_esc(issue_key)}" onclick="fix_all_for_issue(this.dataset.issueKey)">${__('Fix All')}</button>
					`
							: ''
					}
					${
						issue_key === 'sepa_selected_no_mandate' && issue.count > 0
							? `
						<div class="alert alert-warning">
							<strong>${__('Manual Action Required')}</strong><br>
							${__('A mandate needs the consent of the member, so it cannot be created here. Please open each member and arrange a mandate or another payment method.')}
						</div>
					`
							: ''
					}
				</div>
				<div id="${sepa_diag_esc(issue_key)}" class="collapse ${issue.count > 0 && issue.count <= 20 ? 'in' : ''}">
					<div class="frappe-card-body" style="max-height: 400px; overflow-y: auto;">
						${render_issue_members(issue_key, issue.members)}
					</div>
				</div>
			</div>
		`;
	});

	$(page.body).html(html);
}

function render_issue_members(issue_type, members) {
	if (members.length === 0) {
		return `<p class="text-muted text-center">${__('No issues found')}</p>`;
	}

	let html = '<table class="table table-bordered table-hover"><thead><tr>';

	// Dynamic headers based on issue type
	if (issue_type === 'sepa_selected_no_mandate') {
		html += `<th>${__('Member')}</th><th>${__('IBAN')}</th><th>${__('Account Holder')}</th><th>${__('Issue')}</th><th>${__('Actions')}</th>`;
	} else if (issue_type === 'missing_child_table_entries') {
		html += `<th>${__('Member')}</th><th>${__('Mandate Count')}</th><th>${__('Mandate IDs')}</th><th>${__('Actions')}</th>`;
	} else if (issue_type === 'orphaned_child_table_entries') {
		html += `<th>${__('Member')}</th><th>${__('Orphaned Mandate')}</th><th>${__('Reference')}</th><th>${__('Actions')}</th>`;
	} else if (issue_type === 'outdated_child_table_data') {
		html += `<th>${__('Member')}</th><th>${__('Mandate')}</th><th>${__('Current Status')}</th><th>${__('Child Table Status')}</th><th>${__('Differences')}</th><th>${__('Actions')}</th>`;
	} else if (issue_type === 'multiple_current_mandates') {
		html += `<th>${__('Member')}</th><th>${__('Current Count')}</th><th>${__('Mandate IDs')}</th><th>${__('Actions')}</th>`;
	} else if (issue_type === 'mandate_member_data_mismatch') {
		html += `<th>${__('Member')}</th><th>${__('Mandate ID')}</th><th>${__('Mismatch Type')}</th><th>${__('Member IBAN')}</th><th>${__('Mandate IBAN')}</th><th>${__('Member Account Holder')}</th><th>${__('Mandate Account Holder')}</th><th>${__('Actions')}</th>`;
	}

	html += '</tr></thead><tbody>';

	members.forEach((member) => {
		html += '<tr>';

		if (issue_type === 'sepa_selected_no_mandate') {
			let issue_msg = '';

			if (member.banking_status === 'missing_iban') {
				issue_msg = `<span class="label label-danger">${__('Missing IBAN')}</span>`;
			} else if (member.banking_status === 'missing_account_name') {
				issue_msg = `<span class="label label-danger">${__('Missing Account Holder Name')}</span>`;
			} else if (member.banking_status === 'has_banking_data') {
				issue_msg = `<span class="label label-warning">${__('No Active Mandate')}</span>`;
			}

			html += `
				<td><a href="/app/member/${encodeURIComponent(member.member_id)}">${sepa_diag_esc(member.full_name)}</a></td>
				<td><small>${sepa_diag_esc(member.iban) || `<em class="text-muted">${__('Not set')}</em>`}</small></td>
				<td><small>${sepa_diag_esc(member.bank_account_name) || `<em class="text-muted">${__('Not set')}</em>`}</small></td>
				<td>${issue_msg}</td>
			`;
		} else if (issue_type === 'missing_child_table_entries') {
			html += `
				<td><a href="/app/member/${encodeURIComponent(member.member_id)}">${sepa_diag_esc(member.full_name)}</a></td>
				<td>${sepa_diag_esc(member.mandate_count)}</td>
				<td><small>${sepa_diag_esc(member.mandate_ids)}</small></td>
			`;
		} else if (issue_type === 'orphaned_child_table_entries') {
			html += `
				<td><a href="/app/member/${encodeURIComponent(member.member_id)}">${sepa_diag_esc(member.full_name)}</a></td>
				<td>${sepa_diag_esc(member.mandate_name)}</td>
				<td>${sepa_diag_esc(member.mandate_reference)}</td>
			`;
		} else if (issue_type === 'outdated_child_table_data') {
			html += `
				<td><a href="/app/member/${encodeURIComponent(member.member_id)}">${sepa_diag_esc(member.full_name)}</a></td>
				<td>${sepa_diag_esc(member.mandate_id)}</td>
				<td><span class="label label-info">${sepa_diag_esc(member.current_status)}</span></td>
				<td><span class="label label-warning">${sepa_diag_esc(member.child_table_status)}</span></td>
				<td>${sepa_diag_esc(member.differences)}</td>
			`;
		} else if (issue_type === 'multiple_current_mandates') {
			html += `
				<td><a href="/app/member/${encodeURIComponent(member.member_id)}">${sepa_diag_esc(member.full_name)}</a></td>
				<td>${sepa_diag_esc(member.current_count)}</td>
				<td><small>${sepa_diag_esc(member.mandate_ids)}</small></td>
			`;
		} else if (issue_type === 'mandate_member_data_mismatch') {
			// The same names as in the report SEPA Mandate Issues
			const mismatch =
				{
					iban_mismatch: __('IBAN Mismatch'),
					holder_mismatch: __('Account Holder Mismatch'),
					both_mismatch: __('IBAN & Holder Mismatch')
				}[member.mismatch_type] || member.mismatch_type;
			html += `
				<td><a href="/app/member/${encodeURIComponent(member.member_id)}">${sepa_diag_esc(member.full_name)}</a></td>
				<td>${sepa_diag_esc(member.mandate_id)}</td>
				<td>${sepa_diag_esc(mismatch)}</td>
				<td><small>${sepa_diag_esc(member.member_iban)}</small></td>
				<td><small>${sepa_diag_esc(member.mandate_iban)}</small></td>
				<td><small>${sepa_diag_esc(member.member_account_holder)}</small></td>
				<td><small>${sepa_diag_esc(member.mandate_account_holder)}</small></td>
			`;
		}

		html += '<td>';
		if (sepa_diag_by_hand(issue_type)) {
			html += `<a href="/app/member/${encodeURIComponent(member.member_id)}" class="btn btn-xs btn-default">${__('Edit Member')}</a>`;
		} else {
			html += `<button class="btn btn-xs btn-success" data-member-id="${sepa_diag_esc(member.member_id)}" onclick="fix_single_member(this.dataset.memberId)">${__('Fix')}</button>`;
		}
		html += '</td></tr>';
	});

	html += '</tbody></table>';

	return html;
}

// Invoked from onclick= handlers in the diagnostics HTML built above.
// eslint-disable-next-line no-unused-vars
function fix_single_member(member_id) {
	frappe.show_progress(__('Fixing...'), 0, 1, __('Fixing mandate issues for member'));

	frappe.call({
		method: 'verenigingen.verenigingen_payments.page.sepa_mandate_diagnostics.sepa_mandate_diagnostics.fix_member_mandate_issues',
		args: { member_id },
		// Not in callback: that does not run after a server error (#4878)
		always: () => frappe.hide_progress(),
		error: sepa_diag_fix_stopped,
		callback(r) {
			if (r.message && r.message.success) {
				frappe.show_alert({
					message: __('Successfully fixed issues for {0}', [sepa_diag_esc(r.message.member_name)]),
					indicator: 'green'
				});

				// Reload diagnostics
				load_diagnostics(cur_page.page);
			} else {
				frappe.show_alert({
					message: __('Failed to fix issues: {0}', [
						sepa_diag_esc((r.message && r.message.error) || __('Unknown error'))
					]),
					indicator: 'red'
				});
			}
		}
	});
}

// Invoked from onclick= handlers in the diagnostics HTML built above.
// eslint-disable-next-line no-unused-vars
function fix_all_for_issue(issue_type) {
	frappe.confirm(__('This will fix all members with this issue type. Continue?'), () => {
		frappe.show_progress(__('Bulk Fix...'), 0, 1, __('Fixing mandate issues in batch'));

		frappe.call({
			method: 'verenigingen.verenigingen_payments.page.sepa_mandate_diagnostics.sepa_mandate_diagnostics.bulk_fix_mandate_issues',
			args: { issue_type },
			always: () => frappe.hide_progress(),
			error: sepa_diag_fix_stopped,
			callback(r) {
				if (r.message) {
					const { by_hand } = r.message;
					let msg = __('Fixed {0} of {1} members. {2} failures.', [
						r.message.success,
						r.message.total,
						r.message.failed
					]);
					if (by_hand.length) {
						const names = by_hand.slice(0, 10).map((row) => sepa_diag_esc(row.member_name || row.member));
						msg += ` ${__('{0} members have a problem that only a person can solve: {1}', [
							by_hand.length,
							names.join(', ') + (by_hand.length > names.length ? ', ...' : '')
						])}`;
					}

					frappe.show_alert({
						message: msg,
						indicator: r.message.failed > 0 || by_hand.length ? 'orange' : 'green'
					});

					// Reload diagnostics
					load_diagnostics(cur_page.page);
				}
			}
		});
	});
}
