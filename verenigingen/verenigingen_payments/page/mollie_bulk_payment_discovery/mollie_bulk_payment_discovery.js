// Copyright (c) 2025, Molecular Bits and contributors
// For license information, please see license.txt

frappe.pages['mollie-bulk-payment-discovery'].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: 'Mollie Bulk Payment Discovery',
		single_column: true
	});

	// Store filter values
	page.filter_values = {
		retrieval_mode: 'balance_transactions',
		days_back: 7,
		date_offset: 0,
		max_members: null
	};

	// Add action buttons
	page.set_primary_action('Run Discovery', () => {
		run_discovery(page);
	});

	page.add_inner_button('Refresh', () => {
		run_discovery(page);
	});

	// Store bulk process button for later showing/hiding
	page.bulk_process_btn = page.add_inner_button(
		'Process All Processable',
		() => {
			process_bulk_payments(page);
		},
		null,
		'btn-success'
	);

	// Hide bulk process button initially
	$(page.bulk_process_btn).hide();

	// Build the page UI
	$(page.body).html(`
		<div class="mollie-discovery-container">
			<div class="filter-section" style="margin-bottom: 20px; padding: 20px; background: #f8f9fa; border-radius: 4px;">
				<h5>Search Filters</h5>
				<div class="row">
					<div class="col-md-3">
						<div class="form-group">
							<label>Search Method</label>
							<select class="form-control" id="retrieval_mode">
								<option value="balance_transactions">By Balance Transactions (systematic)</option>
								<option value="customer">By Member (iterate through each member)</option>
							</select>
						</div>
					</div>
					<div class="col-md-2">
						<div class="form-group">
							<label>Days Back</label>
							<input type="number" class="form-control" id="days_back" value="7" min="1" max="90">
						</div>
					</div>
					<div class="col-md-2">
						<div class="form-group">
							<label>Date Offset (Days)</label>
							<input type="number" class="form-control" id="date_offset" value="0" min="0">
							<small class="text-muted">Start N days ago</small>
						</div>
					</div>
					<div class="col-md-2" id="max_members_wrapper" style="display: none;">
						<div class="form-group">
							<label>Max Members</label>
							<input type="number" class="form-control" id="max_members" value="" min="1">
							<small class="text-muted">Optional limit</small>
						</div>
					</div>
				</div>
			</div>
			<div class="results-summary" style="display: none;"></div>
			<div class="results-table" style="margin-top: 20px;"></div>
		</div>
	`);

	// Handle search method change to show/hide max_members
	$(page.body).on('change', '#retrieval_mode', function () {
		const mode = $(this).val();
		if (mode === 'customer') {
			$('#max_members_wrapper').show();
		} else {
			$('#max_members_wrapper').hide();
		}
	});
};

function run_discovery(page) {
	const filters = {
		retrieval_mode: $('#retrieval_mode').val() || 'balance_transactions',
		days_back: parseInt($('#days_back').val(), 10) || 7,
		date_offset: parseInt($('#date_offset').val(), 10) || 0,
		max_members: $('#max_members').val() ? parseInt($('#max_members').val(), 10) : null
	};

	call_server({
		method: 'verenigingen.verenigingen_payments.page.mollie_bulk_payment_discovery.mollie_bulk_payment_discovery.run_discovery',
		args: filters,
		freeze_message: __('Discovering payments...'),
		no_answer: __('Failed to run discovery. Check error log for details.'),
		callback(r) {
			if (r.message && r.message.success) {
				render_results(page, r.message.data, filters);
			} else {
				frappe.msgprint({
					title: __('Discovery Failed'),
					message: esc((r.message && r.message.error) || 'Unknown error occurred'),
					indicator: 'red'
				});
			}
		}
	});
}

// Frappe itself releases the page after every answer. After a deadlock or an expired session it shows its
// own message and does not call `error`, so releasing the page there would leave it frozen (#4948).
function call_server({ no_answer, ...opts }) {
	frappe.call({
		...opts,
		freeze: true,
		error() {
			frappe.msgprint({ title: __('Error'), message: no_answer, indicator: 'red' });
		}
	});
}

// Every value below comes from the server: Member names, Mollie API text and
// payment fields. They go into .html() strings, so each is escaped (#3587).
function esc(value) {
	return frappe.utils.escape_html(value === null || value === undefined ? '' : String(value));
}

function render_results(page, data, _filters) {
	const $container = $(page.body).find('.mollie-discovery-container');
	const $summary = $container.find('.results-summary');
	const $table = $container.find('.results-table');

	// Render summary
	const orphaned_count = data.orphaned_transactions ? data.orphaned_transactions.length : 0;
	const error_details = data.error_details || [];

	let summary_html = `
		<div style="padding: 15px; background-color: #e7f3ff; border-left: 4px solid #007bff;">
			<h4 style="margin-top: 0;">Discovery Summary</h4>
			<p><strong>Retrieval Mode:</strong> ${esc(data.retrieval_mode)}</p>
			<p><strong>Summary:</strong> ${esc(data.summary)}</p>

			<h5>Statistics:</h5>
			<ul>
				<li><strong>Total Payments Found (Raw API):</strong> ${esc(data.total_payments_found || 0)}</li>
				<li><strong>Payments After Filtering:</strong> ${esc(data.total_payments_after_filtering || 0)}</li>
				<li style="margin-left: 20px; color: #6c757d;">
					<small>Filtered: ${esc(data.total_filtered_by_date || 0)} by date, ${esc(data.total_filtered_by_duplicate || 0)} duplicates</small>
				</li>
				<li><strong>New/Unprocessed:</strong> ${esc(data.total_new_payments || 0)}</li>
				<li><strong>Orphaned (no member match):</strong> ${orphaned_count}</li>
				<li><strong>Errors:</strong> ${esc(data.errors || 0)}</li>
			</ul>
	`;

	// Add error details if any errors occurred
	if (error_details.length > 0) {
		summary_html += `
			<div style="margin-top: 15px; padding: 10px; background-color: #fff3cd; border-left: 3px solid #ffc107;">
				<h5 style="color: #856404; margin-top: 0;">⚠️ Error Details (${error_details.length})</h5>
				<div style="max-height: 200px; overflow-y: auto;">
					<table class="table table-sm" style="margin-bottom: 0;">
						<thead>
							<tr>
								<th>Item</th>
								<th>Step</th>
								<th>Error Message</th>
							</tr>
						</thead>
						<tbody>
		`;

		error_details.forEach((error) => {
			// Format item display based on what data is available
			let item_display = '';
			if (error.payment_id) {
				item_display = `Payment: ${esc(error.payment_id)}`;
			} else if (error.member) {
				item_display = `Member: ${esc(error.member)}`;
				if (error.member_full_name) {
					item_display += ` (${esc(error.member_full_name)})`;
				}
			} else {
				item_display = 'Unknown';
			}

			summary_html += `
				<tr>
					<td style="font-family: monospace; font-size: 0.9em;">${item_display}</td>
					<td><code>${esc(error.step || 'unknown')}</code></td>
					<td style="color: #721c24;">${esc(error.error)}</td>
				</tr>
			`;
		});

		summary_html += `
						</tbody>
					</table>
				</div>
			</div>
		`;
	}

	summary_html += `
			<p style="margin-top: 15px; color: #6c757d;">
				<em>This is discovery only - no records created. Review results and use
				"Process Payment" button to process selected payments.</em>
			</p>
		</div>
	`;

	$summary.html(summary_html).show();

	// Build payments array from results
	let payments = [];
	const already_processed_payments = [];

	if (data.retrieval_mode === 'customer' && data.customers) {
		// Customer mode: extract from customers array
		data.customers.forEach((customer) => {
			customer.payments.forEach((payment) => {
				const payment_data = {
					payment_id: payment.id,
					member: customer.member,
					member_full_name: customer.member_full_name || '',
					status: payment.status,
					amount: payment.amount_display,
					currency: payment.currency,
					payment_type: payment.payment_type,
					paid_at: payment.paid_at,
					already_processed: payment.already_processed ? 'Yes' : 'No',
					payment_entry: payment.payment_entry || '',
					bank_transaction: payment.bank_transaction || '',
					processable: payment.processable ? 'Yes' : 'No'
				};

				// Separate already-processed from processable payments
				if (payment.already_processed) {
					already_processed_payments.push(payment_data);
				} else if (payment.processable) {
					payments.push(payment_data);
				}
			});
		});
	} else if (data.retrieval_mode === 'balance_transactions' && data.balance_transactions) {
		// Balance mode: payments data is in balance_transactions array
		// This needs to be extracted from the backend result
		// For now, show message
		payments = [];
	}

	// Add orphaned transactions
	if (data.orphaned_transactions) {
		data.orphaned_transactions.forEach((orphan) => {
			payments.push({
				payment_id: orphan.payment_id,
				member: '⚠️ ORPHANED',
				member_full_name: orphan.reason,
				status: orphan.status,
				amount: orphan.amount,
				currency: 'EUR',
				payment_type: orphan.payment_type,
				paid_at: orphan.paid_at,
				already_processed: 'No',
				payment_entry: '',
				bank_transaction: '',
				processable: 'No - Orphaned'
			});
		});
	}

	// Render table
	if (payments.length === 0 && already_processed_payments.length === 0) {
		$table.html('<p class="text-muted">No payments found.</p>');
		$(page.bulk_process_btn).hide();
		return;
	}

	// Count processable payments
	const processable_payments = payments.filter((p) => p.processable === 'Yes' && p.member !== '⚠️ ORPHANED');
	const processable_count = processable_payments.length;

	// Show/hide bulk process button based on processable count
	if (processable_count > 0) {
		$(page.bulk_process_btn).find('span').text(`Process All Processable (${processable_count})`);
		$(page.bulk_process_btn).show();
	} else {
		$(page.bulk_process_btn).hide();
	}

	let html = '';

	// Section 1: Unprocessed/Processable Payments
	if (payments.length > 0) {
		html += `
			<h4 style="margin-top: 20px; margin-bottom: 15px;">
				Unprocessed Payments (${payments.length})
			</h4>
			<table class="table table-bordered">
				<thead>
					<tr>
						<th>Payment ID</th>
						<th>Member</th>
						<th>Member Name</th>
						<th>Status</th>
						<th>Amount</th>
						<th>Type</th>
						<th>Paid At</th>
						<th>Processable</th>
						<th>Actions</th>
					</tr>
				</thead>
				<tbody>
		`;

		payments.forEach((payment) => {
			const is_orphaned = payment.member === '⚠️ ORPHANED';
			const row_class = is_orphaned ? 'table-danger' : '';

			html += `
				<tr class="${row_class}">
					<td style="font-family: monospace;">${esc(payment.payment_id)}</td>
					<td>${esc(payment.member)}</td>
					<td>${esc(payment.member_full_name)}</td>
					<td>${format_status(payment.status)}</td>
					<td>${esc(payment.amount)}</td>
					<td>${esc(payment.payment_type)}</td>
					<td>${esc(payment.paid_at || '')}</td>
					<td>${format_processable(payment.processable)}</td>
					<td>
						${
							payment.processable === 'Yes' && !is_orphaned
								? `<button class="btn btn-sm btn-primary process-payment" data-payment-id="${esc(payment.payment_id)}">
								Process
							</button>`
								: '<span class="text-muted">N/A</span>'
						}
					</td>
				</tr>
			`;
		});

		html += '</tbody></table>';
	}

	// Section 2: Already Processed Payments (for audit/reference)
	if (already_processed_payments.length > 0) {
		html += `
			<div style="margin-top: 30px; padding: 15px; background-color: #f8f9fa; border-radius: 4px;">
				<h4 style="margin-top: 0; color: #28a745;">
					✓ Already Processed Payments (${already_processed_payments.length})
				</h4>
				<p class="text-muted" style="margin-bottom: 15px;">
					<em>These payments have already been processed and created Bank Transactions/Payment Entries.
					Shown for reference only.</em>
				</p>
				<div style="max-height: 400px; overflow-y: auto;">
					<table class="table table-sm table-bordered">
						<thead>
							<tr>
								<th>Payment ID</th>
								<th>Member</th>
								<th>Amount</th>
								<th>Paid At</th>
								<th>Payment Entry</th>
								<th>Bank Transaction</th>
							</tr>
						</thead>
						<tbody>
		`;

		already_processed_payments.forEach((payment) => {
			html += `
				<tr class="table-success">
					<td style="font-family: monospace; font-size: 0.9em;">${esc(payment.payment_id)}</td>
					<td>${esc(payment.member)}</td>
					<td>${esc(payment.amount)}</td>
					<td style="font-size: 0.9em;">${esc(payment.paid_at || '')}</td>
					<td>${payment.payment_entry ? `<code>${esc(payment.payment_entry)}</code>` : '-'}</td>
					<td>${payment.bank_transaction ? `<code>${esc(payment.bank_transaction)}</code>` : '-'}</td>
				</tr>
			`;
		});

		html += `
						</tbody>
					</table>
				</div>
			</div>
		`;
	}

	$table.html(html);

	// Store processable payment IDs on page for bulk processing
	page.processable_payment_ids = processable_payments.map((p) => p.payment_id);

	// Attach click handlers
	$table.find('.process-payment').on('click', function () {
		const payment_id = $(this).data('payment-id');
		process_single_payment(payment_id, page);
	});
}

function format_status(status) {
	const colors = {
		paid: 'success',
		pending: 'warning',
		failed: 'danger',
		expired: 'danger',
		canceled: 'danger'
	};
	const color = colors[status] || 'secondary';
	return `<span class="badge badge-${color}">${esc(status)}</span>`;
}

function format_processable(value) {
	if (value === 'Yes') {
		return '<span style="color: #28a745; font-weight: bold;">✓ Yes</span>';
	} else if (value && value.includes('Orphaned')) {
		return `<span style="color: #dc3545; font-weight: bold;">✗ ${esc(value)}</span>`;
	}
	return '<span style="color: #6c757d;">✗ No</span>';
}

function process_single_payment(payment_id, page) {
	frappe.confirm(__('Process payment {0}?', [esc(payment_id)]), () => {
		call_server({
			method: 'verenigingen.verenigingen_payments.page.mollie_bulk_payment_discovery.mollie_bulk_payment_discovery.process_payment',
			args: {
				payment_id
			},
			freeze_message: __('Processing payment...'),
			no_answer: __(
				'No answer from the server. The payment can already be booked. Use "Run Discovery" to see if it is left.'
			),
			callback(r) {
				if (r.message && r.message.success) {
					frappe.msgprint({
						title: __('Success'),
						message: with_messages(__('Payment processed successfully'), r.message.data || {}),
						indicator: 'green'
					});
					// Refresh the results, once Frappe has released the page
					setTimeout(() => run_discovery(page));
				} else {
					show_single_failure(r.message || {});
				}
			}
		});
	});
}

// Every skipped payment has a reason, under one of two names
function skip_reason(data) {
	const reason = data.skipped_reason || data.message;
	const status = data.payment_status || (/status '([^']+)'/.exec(reason) || [])[1];
	if (status && status !== 'paid') {
		return __('Mollie has not received the money for this payment (status: {0}).', [status]);
	}
	return reason || __('The server gave no reason.');
}

function show_single_failure(answer) {
	const data = answer.data || {};
	const skipped = data.status === 'skipped';
	const error = skipped ? skip_reason(data) : answer.error || data.error;
	if (!data.booked) {
		frappe.msgprint({
			title: skipped ? __('Payment Skipped') : __('Processing Failed'),
			message: with_messages(error || 'Unknown error', data),
			indicator: skipped ? 'orange' : 'red'
		});
		return;
	}
	// A donation can be booked while a later step failed; another process can have booked it too
	const name = data.payment_entry || data.bank_transaction;
	const booked = name ? __('This payment is booked: {0}.', [esc(name)]) : __('This payment is booked.');
	const rest = with_messages(error, data);
	frappe.msgprint({
		title: __('Payment Is Booked'),
		message: `<p>${booked}</p>${rest ? `<p>${rest}</p>` : ''}`,
		indicator: 'orange'
	});
}

function process_bulk_payments(page) {
	const payment_ids = page.processable_payment_ids || [];

	if (payment_ids.length === 0) {
		frappe.msgprint({
			title: __('No Payments'),
			message: __('No processable payments found'),
			indicator: 'orange'
		});
		return;
	}

	frappe.confirm(
		__(
			'Process {0} payments in bulk?<br><br>This will create Bank Transactions and Payment Entries for all processable payments.',
			[payment_ids.length]
		),
		() => {
			call_server({
				method: 'verenigingen.verenigingen_payments.page.mollie_bulk_payment_discovery.mollie_bulk_payment_discovery.process_bulk_payments',
				args: {
					payment_ids
				},
				freeze_message: __('Processing {0} payments...', [payment_ids.length]),
				no_answer: __(
					'No answer from the server. Some payments can already be booked. Use "Run Discovery" to see which ones are left.'
				),
				callback(r) {
					if (r.message && r.message.success) {
						const data = r.message.data;
						render_bulk_results(data);

						// Refresh the discovery to see updated status
						setTimeout(() => run_discovery(page), 1500);
					} else {
						frappe.msgprint({
							title: __('Bulk Processing Failed'),
							message: esc((r.message && r.message.error) || 'Unknown error occurred'),
							indicator: 'red'
						});
					}
				}
			});
		}
	);
}

// The text, and under it what the server had to say about this payment
function with_messages(text, detail) {
	return [text, ...(detail.messages || [])].filter(Boolean).map(esc).join(' <br>');
}

function render_bulk_results(data) {
	const stopped = data.stopped
		? `<p class="bulk-stopped" style="color: #dc3545;">
				<strong>${__('Processing stopped before the end.')}</strong> ${esc(data.stopped)}
				${__('Payments that are booked stay booked. The others can be processed again.')}
			</p>`
		: '';
	let message = `
		<div style="padding: 10px;">
			${stopped}
			<h5>Bulk Processing Results</h5>
			<table class="table table-sm">
				<tr>
					<td><strong>Total Payments:</strong></td>
					<td>${esc(data.total)}</td>
				</tr>
				<tr style="color: #28a745;">
					<td><strong>Successfully Processed:</strong></td>
					<td>${esc(data.processed)}</td>
				</tr>
				<tr style="color: #6c757d;">
					<td><strong>Already Processed:</strong></td>
					<td>${esc(data.already_processed)}</td>
				</tr>
				<tr style="color: #ffc107;">
					<td><strong>Skipped:</strong></td>
					<td>${esc(data.skipped)}</td>
				</tr>
				<tr style="color: #dc3545;">
					<td><strong>Errors:</strong></td>
					<td>${esc(data.errors)}</td>
				</tr>
				<tr>
					<td><strong>Not Tried:</strong></td>
					<td class="bulk-not-tried-count">${esc(data.not_tried || 0)}</td>
				</tr>
			</table>
	`;

	// After an error (a stop is one too): which payments are booked, which failed and which were not tried.
	// Also if a payment has a message.
	const has_messages = (data.details || []).some((detail) => (detail.messages || []).length > 0);
	if ((data.errors > 0 || has_messages) && data.details) {
		const labels = {
			success: __('Processed'),
			already_processed: __('Already processed'),
			skipped: __('Skipped'),
			error: __('Error'),
			not_tried: __('Not tried')
		};
		const rows = data.details.map((detail) => {
			let reason = '';
			if (detail.status === 'error') {
				reason = detail.error || detail.message || __('Unknown error');
			} else if (detail.status === 'skipped') {
				reason = skip_reason(detail);
			}
			return `
				<tr>
					<td>${esc(labels[detail.status] || detail.status)}</td>
					<td>${detail.booked ? __('Yes') : __('No')}</td>
					<td style="font-family: monospace; font-size: 0.9em;">${esc(detail.payment_id)}</td>
					<td style="color: #721c24;">${with_messages(reason, detail)}</td>
				</tr>
			`;
		});
		message += `
			<div class="bulk-payments" style="margin-top: 15px; max-height: 300px; overflow-y: auto;">
				<table class="table table-sm table-bordered">
					<thead>
						<tr>
							<th>${__('Result')}</th>
							<th>${__('Booked')}</th>
							<th>${__('Payment ID')}</th>
							<th>${__('Reason')}</th>
						</tr>
					</thead>
					<tbody>${rows.join('')}</tbody>
				</table>
			</div>
		`;
	}

	message += '</div>';

	let indicator = 'green';
	let title = __('Bulk Processing Completed Successfully');
	if (data.stopped) {
		indicator = 'red';
		title = __('Bulk Processing Stopped');
	} else if (data.errors > 0) {
		indicator = 'orange';
		title = __('Bulk Processing Completed with Errors');
	}

	frappe.msgprint({
		title,
		message,
		indicator,
		wide: true
	});
}
