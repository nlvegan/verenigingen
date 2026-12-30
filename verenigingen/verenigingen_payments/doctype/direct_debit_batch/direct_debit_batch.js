/**
 * @fileoverview Direct Debit Batch DocType Frontend Controller for Verenigingen Association Management
 *
 * This controller manages the Direct Debit Batch DocType interface, handling SEPA direct debit
 * batch processing for automated payment collection from association members. It orchestrates
 * the complete workflow from invoice aggregation to bank submission and payment reconciliation.
 *
 * @description Business Context:
 * Direct Debit Batches are used to collect membership fees, donations, and other payments
 * automatically from members who have provided SEPA mandates. The system ensures compliance
 * with European banking regulations and Dutch financial requirements while providing
 * efficient payment processing for the association.
 *
 * @description Key Features:
 * - SEPA direct debit batch creation and management
 * - Mandate validation and compliance checking
 * - SEPA XML file generation for bank submission
 * - Payment processing status tracking
 * - Return processing and error handling
 * - Integration with ERPNext invoicing system
 * - Compliance with Dutch banking standards
 *
 * @description Workflow Stages:
 * 1. Draft: Batch creation and invoice loading
 * 2. Generated: SEPA file generation and validation
 * 3. Submitted: Bank submission and processing
 * 4. Processed: Payment completion and reconciliation
 * 5. Failed/Returned: Error handling and retry logic
 *
 * @description Integration Points:
 * - Links to Sales Invoice for payment collection
 * - Connects to SEPA Mandate for authorization validation
 * - Integrates with Payment Entry for accounting
 * - Coordinates with Member DocType for payment methods
 * - Links to banking systems for file submission
 *
 * @author Verenigingen Development Team
 * @version 2025-01-13
 * @since 1.0.0
 *
 * @requires frappe - Frappe Framework client-side API
 * @requires sepa-utils.js - SEPA processing utilities
 * @requires payment-utils.js - Payment processing utilities
 *
 * @example
 * // Controller is loaded automatically for Direct Debit Batch forms
 * frappe.ui.form.on('Direct Debit Batch', {
 *   refresh: function(frm) {
 *     // Batch form initialization and status-based UI
 *   }
 * });
 */

/**
 * Main Direct Debit Batch DocType Form Controller
 *
 * Handles the complete SEPA direct debit batch lifecycle including creation,
 * validation, file generation, bank submission, and payment reconciliation.
 */
frappe.ui.form.on('Direct Debit Batch', {
	/**
	 * Form Refresh Event Handler
	 *
	 * Configures the batch processing interface based on current status and workflow stage.
	 * Manages status indicators, action buttons, and validation controls for SEPA processing.
	 *
	 * @description Status-Based UI Configuration:
	 * - Draft: Shows invoice loading and mandate validation controls
	 * - Generated: Enables SEPA file generation and download
	 * - Submitted: Provides bank submission and processing controls
	 * - Processed: Shows completion status and reconciliation options
	 *
	 * @description SEPA Compliance Features:
	 * - Validates mandate authorization and validity
	 * - Ensures proper SEPA XML format generation
	 * - Manages payment processing deadlines and constraints
	 * - Handles return processing and error recovery
	 *
	 * @param {Object} frm - Frappe Form object containing batch document
	 * @param {string} frm.doc.status - Current batch processing status
	 * @param {boolean} frm.doc.sepa_file_generated - SEPA file generation flag
	 * @param {Array} frm.doc.invoices - Collection of invoices in the batch
	 *
	 * @example
	 * // Status-based button configuration:
	 * // Draft: "Load Unpaid Invoices", "Validate Mandates"
	 * // Generated: "Generate SEPA File", "Download SEPA File"
	 * // Submitted: "Submit to Bank", "Process Returns"
	 */
	refresh(frm) {
		// Add status indicator with color
		if (frm.doc.status) {
			const status_colors = {
				Draft: 'gray',
				Generated: 'blue',
				Submitted: 'orange',
				Processed: 'green',
				Failed: 'red',
				Cancelled: 'gray',
				'Partially Processed': 'yellow',
				// #774: collection-time shortfall (add_invoices_to_batch_optimized)
				// -- distinct from "Partially Failed" (a bounced payment found in a
				// bank return file, post-submission).
				'Partially Collected': 'yellow',
				'Partially Failed': 'yellow'
			};
			frm.page.set_indicator(__(frm.doc.status), status_colors[frm.doc.status] || 'gray');
		}

		// Set field properties based on status
		set_field_properties(frm);

		// Add batch summary section
		add_batch_summary(frm);

		// Add action buttons based on status
		if (frm.doc.docstatus === 0 && !frm.doc.sepa_file_generated) {
			// Draft state. With a file, the rows cannot be changed (#4918).
			//
			// "Load Unpaid Invoices" calls `load_unpaid_invoices`, gated at the
			// CRITICAL security level -- only reachable via an assigned Role
			// Profile of Treasurer / National Board Member / Verenigingen Admin /
			// Verenigingen System Administrator. The DocType's own "Verenigingen
			// Staff" role (create/write) is a lower bar than that, so a Staff
			// user could open this Draft batch and see a button that always
			// ends in "Access denied" (#1221). Ask the server -- the actual
			// authorization decision, not a client-side guess at the role list --
			// before showing it.
			frappe.call({
				method: 'verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch.can_load_unpaid_invoices',
				callback(r) {
					if (r.message) {
						frm.add_custom_button(
							__('Load Unpaid Invoices'),
							() => {
								load_unpaid_invoices(frm);
							},
							__('Get Items')
						);
					}
				}
			});

			frm.add_custom_button(__('Validate Mandates'), () => {
				validate_mandates(frm);
			});
		}

		if (frm.doc.docstatus === 1 && !frm.doc.sepa_file_generated) {
			frm.add_custom_button(
				__('Generate SEPA File'),
				() => {
					generate_sepa_file_dialog(frm);
				},
				__('Actions')
			).addClass('btn-primary');
		}

		if (frm.doc.docstatus === 1 && frm.doc.sepa_file_generated && frm.doc.status !== 'Processed') {
			frm.add_custom_button(
				__('Submit to Bank'),
				() => {
					submit_to_bank_dialog(frm);
				},
				__('Actions')
			).addClass('btn-primary');

			frm.add_custom_button(__('Download SEPA File'), () => {
				window.open(frm.doc.sepa_file);
			});
		}

		if (frm.doc.docstatus < 2 && frm.doc.sepa_file_generated && !frm.doc.submitted_on) {
			frm.add_custom_button(
				__('The file was not sent to the bank'),
				() => {
					confirm_file_not_sent(frm);
				},
				__('Actions')
			);
		}

		const sent_shortfall = frm.doc.status === 'Partially Collected' && frm.doc.submitted_on;
		const to_process = frm.doc.docstatus === 1 && (frm.doc.status === 'Submitted' || sent_shortfall);
		if (to_process) {
			frm.add_custom_button(
				__('Process Returns'),
				() => {
					process_returns_dialog(frm);
				},
				__('Actions')
			);
		}

		if (to_process || can_book_again(frm)) {
			frm.add_custom_button(
				__('Mark as Processed'),
				() => {
					mark_as_processed_dialog(frm);
				},
				__('Actions')
			).addClass('btn-primary');
		}

		advise_after_failed_booking(frm);

		// Add quick filters for invoice table
		if (frm.doc.invoices && frm.doc.invoices.length > 0) {
			add_invoice_filters(frm);
		}
	},

	// The standard Cancel. The server refuses it for a batch that the bank may collect (#4836), so ask first.
	before_cancel(frm) {
		const has_file = frm.doc.sepa_file_generated || frm.doc.submitted_on;
		if (!has_file || frm.doc.status === 'Rolled Back') return;
		frappe.validated = false;
		confirm_not_collected(frm);
	},

	onload(frm) {
		// Set field properties when form loads
		set_field_properties(frm);

		// Set up real-time updates
		setup_realtime_updates(frm);

		// Add custom CSS for better UI
		add_custom_styles(frm);

		// Set query filters
		frm.set_query('invoice', 'invoices', () => {
			return {
				filters: {
					status: ['in', ['Unpaid', 'Overdue', 'Partly Paid']],
					docstatus: 1
				}
			};
		});
	},

	sequence_type(frm) {
		// Update help text and warnings based on the SEPA sequence type (SeqTp).
		// Note: batch_type is the scheme (CORE/B2B/COR1); the FRST/RCUR/OOFF/FNAL
		// guidance below belongs to sequence_type.
		const sequence_info = {
			FRST: {
				help: __('First collection - Use for new mandates'),
				warning: __('Ensure all mandates are properly signed before using FRST')
			},
			RCUR: {
				help: __('Recurring collection - Use for existing mandates'),
				warning: null
			},
			OOFF: {
				help: __('One-off collection - Single payment only'),
				warning: __('Mandates will not be reusable after this collection')
			},
			FNAL: {
				help: __('Final collection - Last payment before mandate cancellation'),
				warning: __('Mandates will be cancelled after this collection')
			}
		};

		const info = sequence_info[frm.doc.sequence_type];
		if (info) {
			frm.set_df_property('sequence_type', 'description', info.help);
			if (info.warning) {
				frappe.msgprint({
					title: __('Important'),
					message: info.warning,
					indicator: 'orange'
				});
			}
		}
	},

	batch_date(frm) {
		// Validate collection date (must be at least 2 business days in future)
		if (frm.doc.batch_date) {
			const today = frappe.datetime.get_today();
			const batch_date = frm.doc.batch_date;
			const days_diff = frappe.datetime.get_diff(batch_date, today);

			if (days_diff < 2) {
				frappe.msgprint({
					title: __('Warning'),
					message: __('Collection date should be at least 2 business days in the future'),
					indicator: 'orange'
				});
			}
		}
	},

	generate_sepa_file(frm) {
		// Handle button field trigger for SEPA file generation
		if (frm.doc.docstatus !== 1) {
			frappe.msgprint(__('Please submit the batch before generating SEPA file'));
			return;
		}

		// Use the dialog approach for consistency
		generate_sepa_file_dialog(frm);
	}
});

// Child table events -- registered on the CHILD doctype 'Direct Debit Batch Invoice',
// not the parent 'Direct Debit Batch' and not the nonexistent 'Direct Debit Invoice'
// (#1251). Frappe dispatches `<fieldname>_add` / `<fieldname>_remove` with the CHILD
// row's doctype (frappe/public/js/frappe/form/grid.js:1046 and
// frappe/public/js/frappe/form/grid_row.js:111), and a field-change trigger on a
// child-table field is bound the same way (frappe/public/js/frappe/form/form.js:
// 305-326: `frappe.model.on(df.options, "*", ...)`, `df.options` being the child
// doctype) -- so all three handlers belong together here, exactly like erpnext's
// `items_add` on "<Parent> Item" (erpnext/public/js/controllers/transaction.js).
//
// `invoices_add` only ever sees a populated `row.invoice` when a row is duplicated
// in the grid (copy_doc) -- NOT when "Load Unpaid Invoices" adds rows via
// `frm.add_child('invoices', inv)` below, which does not go through the grid and so
// never fires this trigger (frappe/public/js/frappe/model/create_new.js:add_child).
// So there is no N+1 and no risk of overwriting the loader's already-correct
// iban/bic/mandate values.
frappe.ui.form.on('Direct Debit Batch Invoice', {
	invoices_add(frm, cdt, cdn) {
		// Auto-populate mandate info when invoice is selected
		fill_row_mandate_from_invoice(frm, cdt, cdn, false);
	},

	invoice(frm, cdt, cdn) {
		// A user picking an invoice in a blank row (#1262): `invoices_add` fires before the
		// pick, so this field-change handler is what fills the row. A row re-pointed at another
		// invoice must not keep the previous invoice's mandate, so refusals clear it. The server
		// (DirectDebitBatch.before_validate) does the same for rows saved without this form.
		fill_row_mandate_from_invoice(frm, cdt, cdn, true);
	},

	invoices_remove(frm) {
		// Update totals when invoice is removed
		update_batch_totals(frm);
	},

	amount(frm) {
		// Update totals when amount changes
		update_batch_totals(frm);
	}
});

// Fill one batch row's iban/bic/mandate fields from its invoice's member.
// clear_on_refusal: blank the mandate fields when no usable mandate comes back.
function fill_row_mandate_from_invoice(frm, cdt, cdn, clear_on_refusal) {
	const row = locals[cdt][cdn];
	if (!row.invoice) {
		return;
	}
	const clear_row = () => {
		if (!clear_on_refusal) {
			return;
		}
		// Literal field names, not a loop: test_js_field_writes_match_schema refuses a
		// variable field argument so every written field is checked against the schema.
		frappe.model.set_value(cdt, cdn, 'iban', '');
		frappe.model.set_value(cdt, cdn, 'bic', '');
		frappe.model.set_value(cdt, cdn, 'mandate_reference', '');
		frappe.model.set_value(cdt, cdn, 'mandate_sign_date', '');
	};
	frappe.call({
		method: 'verenigingen.verenigingen_payments.api.sepa_batch_ui.get_invoice_mandate_info',
		args: { invoice: row.invoice, batch_name: frm.is_new() ? undefined : frm.doc.name },
		callback(r) {
			// Unwrap OperationResult format
			const data = unwrapOperationResult(r.message);
			// A refusal (e.g. ambiguous or missing mandate) arrives as a normal 200
			// {valid: false, error}. Without this check every field below was set to
			// undefined, blanking the row with no explanation (#1220).
			if (data && data.valid === false) {
				frappe.msgprint({
					title: __('Could not load mandate details'),
					indicator: 'red',
					message: frappe.utils.escape_html(data.error || __('Could not load mandate details'))
				});
				clear_row();
				return;
			}
			if (!data) {
				clear_row();
				return;
			}
			frappe.model.set_value(cdt, cdn, 'iban', data.iban);
			frappe.model.set_value(cdt, cdn, 'bic', data.bic);
			frappe.model.set_value(cdt, cdn, 'mandate_reference', data.mandate_reference);
			// Child doctype field is `mandate_sign_date`, not `mandate_date`
			// (direct_debit_batch_invoice.json) -- setting the wrong name is a
			// silent no-op that left this field permanently blank.
			frappe.model.set_value(cdt, cdn, 'mandate_sign_date', data.mandate_date);
		}
	});
}

// Helper function to update batch totals
function update_batch_totals(frm) {
	const total_amount = frm.doc.invoices.reduce((sum, invoice) => sum + (invoice.amount || 0), 0);
	frm.set_value('total_amount', total_amount);
	frm.set_value('entry_count', frm.doc.invoices.length);
}

// Helper functions
function add_batch_summary(frm) {
	if (!frm.doc.invoices || frm.doc.invoices.length === 0) {
		return;
	}

	const summary = calculate_batch_summary(frm);

	const summary_html = `
        <div class="row dashboard-section">
            <div class="col-sm-3">
                <div class="stat-card">
                    <div class="stat-label">${__('Total Invoices')}</div>
                    <div class="stat-value">${summary.total_count}</div>
                </div>
            </div>
            <div class="col-sm-3">
                <div class="stat-card">
                    <div class="stat-label">${__('Total Amount')}</div>
                    <div class="stat-value">€${format_currency(summary.total_amount)}</div>
                </div>
            </div>
            <div class="col-sm-3">
                <div class="stat-card success">
                    <div class="stat-label">${__('Ready')}</div>
                    <div class="stat-value">${summary.ready_count}</div>
                    <div class="stat-subtitle">€${format_currency(summary.ready_amount)}</div>
                </div>
            </div>
            <div class="col-sm-3">
                <div class="stat-card warning">
                    <div class="stat-label">${__('Issues')}</div>
                    <div class="stat-value">${summary.issue_count}</div>
                    <div class="stat-subtitle">${summary.issue_count > 0 ? __('Need attention') : __('All good')}</div>
                </div>
            </div>
        </div>
    `;

	// Display summary as a dashboard using set_intro
	// This is the proper way to display dynamic HTML in Frappe forms
	frm.dashboard.set_headline_alert(summary_html, 'blue');
}

function calculate_batch_summary(frm) {
	// As the total on the server: without the rows that the file left out (#4918).
	const rows = frm.doc.invoices.filter(
		(inv) => !(frm.doc.sepa_file_generated && inv.status === 'Failed' && inv.result_code === 'NOT_IN_FILE')
	);
	const summary = {
		total_count: rows.length,
		total_amount: 0,
		ready_count: 0,
		ready_amount: 0,
		issue_count: 0
	};

	rows.forEach((inv) => {
		summary.total_amount += inv.amount || 0;

		if (inv.iban && inv.mandate_reference) {
			summary.ready_count++;
			summary.ready_amount += inv.amount || 0;
		} else {
			summary.issue_count++;
		}
	});

	return summary;
}

function add_invoice_filters(frm) {
	// Add filter buttons above the invoice table
	const filter_html = `
        <div class="invoice-filters mb-3">
            <button class="btn btn-xs btn-default filter-btn active" data-filter="all">
                ${__('All')} (${frm.doc.invoices.length})
            </button>
            <button class="btn btn-xs btn-default filter-btn" data-filter="ready">
                ${__('Ready')} (<span class="ready-count">0</span>)
            </button>
            <button class="btn btn-xs btn-default filter-btn" data-filter="issues">
                ${__('Has Issues')} (<span class="issue-count">0</span>)
            </button>
            <button class="btn btn-xs btn-default filter-btn" data-filter="processed">
                ${__('Processed')} (<span class="processed-count">0</span>)
            </button>
        </div>
    `;

	$(frm.fields_dict.invoices.wrapper).prepend(filter_html);

	// Update counts
	update_filter_counts(frm);

	// Add click handlers
	$(frm.fields_dict.invoices.wrapper)
		.find('.filter-btn')
		.on('click', function () {
			const filter = $(this).data('filter');
			apply_invoice_filter(frm, filter);

			// Update active state
			$(this).siblings().removeClass('active');
			$(this).addClass('active');
		});
}

function update_filter_counts(frm) {
	const counts = { ready: 0, issues: 0, processed: 0 };

	frm.doc.invoices.forEach((inv) => {
		if (inv.status === 'Successful' || inv.status === 'Failed') {
			counts.processed++;
		} else if (inv.iban && inv.mandate_reference) {
			counts.ready++;
		} else {
			counts.issues++;
		}
	});

	$(frm.fields_dict.invoices.wrapper).find('.ready-count').text(counts.ready);
	$(frm.fields_dict.invoices.wrapper).find('.issue-count').text(counts.issues);
	$(frm.fields_dict.invoices.wrapper).find('.processed-count').text(counts.processed);
}

function apply_invoice_filter(frm, filter) {
	const rows = $(frm.fields_dict.invoices.wrapper).find('.grid-row');

	rows.each(function () {
		// Get the actual row index from the data attribute
		const row_idx = $(this).attr('data-idx');
		if (!row_idx) {
			return; // Skip if no index found
		}

		const row_data = frm.doc.invoices[parseInt(row_idx, 10) - 1]; // Frappe uses 1-based indexing
		if (!row_data) {
			return; // Skip if row data not found
		}

		let show = true;

		if (filter === 'ready') {
			show = row_data.iban && row_data.mandate_reference;
		} else if (filter === 'issues') {
			show = !row_data.iban || !row_data.mandate_reference;
		} else if (filter === 'processed') {
			show = row_data.status === 'Successful' || row_data.status === 'Failed';
		}

		$(this).toggle(show);
	});
}

function load_unpaid_invoices(frm) {
	const dialog = new frappe.ui.Dialog({
		title: __('Load Unpaid Invoices'),
		fields: [
			{
				fieldname: 'date_range',
				label: __('Due Date Range'),
				fieldtype: 'Select',
				options: [
					{ value: 'overdue', label: __('Overdue Only') },
					{ value: 'due_this_week', label: __('Due This Week') },
					{ value: 'due_this_month', label: __('Due This Month') },
					{ value: 'all', label: __('All Unpaid') }
				],
				default: 'overdue'
			},
			{
				fieldname: 'membership_type',
				label: __('Membership Type'),
				fieldtype: 'Link',
				options: 'Membership Type'
			},
			{
				fieldname: 'limit',
				label: __('Maximum Invoices'),
				fieldtype: 'Int',
				default: 100
			}
		],
		primary_action_label: __('Load Invoices'),
		primary_action(values) {
			frappe.call({
				method: 'verenigingen.verenigingen_payments.api.sepa_batch_ui.load_unpaid_invoices',
				args: values,
				callback(r) {
					// Unwrap OperationResult format
					const data = unwrapOperationResult(r.message);
					if (data && data.length > 0) {
						// Set defaults if new batch
						if (!frm.doc.batch_description) {
							frm.set_value('batch_date', values.collection_date || frappe.datetime.get_today());
							frm.set_value(
								'batch_description',
								`Membership payments batch - ${frappe.datetime.get_today()}`
							);
							frm.set_value('batch_type', 'CORE');
							frm.set_value('sequence_type', 'RCUR');
							frm.set_value('currency', 'EUR');
						}

						// Add invoices to batch.
						//
						// A row the server could not resolve a Membership for carries
						// `unbatchable_reason` (#1239). It is NOT added: `membership` is a
						// reqd Link on the child row, so adding it would make the whole
						// batch unsaveable -- the exact failure this fix removes. It is
						// not silently dropped either; the reasons are reported below, so
						// staff see which invoices were held back and why.
						const unbatchable = data.filter((inv) => inv.unbatchable_reason);
						const batchable = data.filter((inv) => !inv.unbatchable_reason);

						batchable.forEach((inv) => {
							const exists = frm.doc.invoices.find((i) => i.invoice === inv.invoice);
							if (!exists) {
								frm.add_child('invoices', inv);
							}
						});
						frm.refresh_field('invoices');

						if (unbatchable.length) {
							frappe.msgprint({
								title: __('{0} invoices could not be batched', [unbatchable.length]),
								indicator: 'orange',
								message: `${__('These invoices were left out because no membership could be resolved for them:')}<ul>${unbatchable
									.map(
										(inv) =>
											`<li>${frappe.utils.escape_html(inv.invoice)} &mdash; ${frappe.utils.escape_html(inv.unbatchable_reason)}</li>`
									)
									.join('')}</ul>`
							});
						}

						// Update totals after adding invoices
						const total_amount = frm.doc.invoices.reduce((sum, invoice) => sum + (invoice.amount || 0), 0);
						frm.set_value('total_amount', total_amount);
						frm.set_value('entry_count', frm.doc.invoices.length);

						frm.dirty();

						// #1219: the "Maximum Invoices" limit above can truncate the page
						// silently. `r.total_eligible` is a sibling of `r.message`, not
						// nested inside it (see load_unpaid_invoices' docstring), so it is
						// read off `r` directly rather than off `data`.
						frappe.show_alert(verenigingen.utils.formatLoadedInvoicesAlert(data.length, r.total_eligible));

						dialog.hide();
						add_batch_summary(frm);
					} else {
						frappe.msgprint(__('No unpaid invoices found matching criteria'));
					}
				},
				// load_unpaid_invoices is @handle_api_error-wrapped, so a validation failure is a
				// real HTTP 400 carrying {message: {success: false, error: {message}}}. frappe's
				// request.js never calls `callback` for a non-200, and has no 400 handler, so
				// the failure reaches here as the xhr (a 417 hands over the parsed body; 403/500
				// pass nothing and frappe has already shown its own dialog). Measured through
				// the real WSGI app, 2026-11-18 (#1220).
				error(xhr) {
					const body = (xhr && xhr.responseJSON) || xhr;
					if (!body || typeof body !== 'object') {
						return;
					}
					const fallback = __('Could not load unpaid invoices');
					const message = verenigingen.utils.isFailureResult(body.message)
						? verenigingen.utils.getErrorMessage(body.message, fallback)
						: verenigingen.utils.getHttpErrorMessage(body, fallback);
					frappe.msgprint({
						title: fallback,
						indicator: 'red',
						message: frappe.utils.escape_html(message)
					});
				}
			});
		}
	});

	dialog.show();
}

function validate_mandates(frm) {
	if (!frm.doc.invoices || frm.doc.invoices.length === 0) {
		frappe.msgprint(__('No invoices to validate'));
		return;
	}

	frappe.show_progress(__('Validating'), 0, frm.doc.invoices.length);
	let processed = 0;
	const failures = [];
	const clientValidationErrors = [];

	// First do client-side IBAN validation if available
	if (window.IBANValidator) {
		frm.doc.invoices.forEach((inv, idx) => {
			if (inv.iban) {
				const validation = window.IBANValidator.validate(inv.iban);
				if (!validation.valid) {
					clientValidationErrors.push({
						idx,
						invoice: inv.invoice,
						error: validation.error
					});
				}
			}
		});

		// Show client validation errors if any
		if (clientValidationErrors.length > 0) {
			let errorMsg = `${__('Invalid IBANs found:')}<br>`;
			clientValidationErrors.forEach((err) => {
				errorMsg += `<br>Invoice ${err.invoice}: ${err.error}`;
			});
			frappe.msgprint({
				title: __('IBAN Validation Failed'),
				message: errorMsg,
				indicator: 'red'
			});
		}
	}

	frm.doc.invoices.forEach((inv, idx) => {
		let succeeded = false;
		frappe.call({
			method: 'verenigingen.verenigingen_payments.api.sepa_batch_ui.validate_invoice_mandate',
			args: {
				invoice: inv.invoice,
				// The server derives the member from the invoice (#1090); batch_name is
				// omitted for an unsaved batch, which has no real name yet.
				batch_name: frm.is_new() ? undefined : frm.doc.name
			},
			callback(r) {
				succeeded = true;

				// Unwrap OperationResult format
				const data = unwrapOperationResult(r.message);
				if (data) {
					if (data.valid) {
						// Format IBAN if validator is available
						let iban = data.iban;
						if (window.IBANValidator && iban) {
							const validation = window.IBANValidator.validate(iban);
							if (validation.valid) {
								iban = validation.formatted;
							}
						}

						frappe.model.set_value(inv.doctype, inv.name, 'iban', iban);
						frappe.model.set_value(inv.doctype, inv.name, 'bic', data.bic);
						frappe.model.set_value(inv.doctype, inv.name, 'mandate_reference', data.mandate_reference);
						// Same field-name bug as the invoices_add handler above
						// (mandate_sign_date, not mandate_date) -- this one was reachable
						// today, not just latent behind #1251's dead registration. The
						// "Validate Mandates" button itself has no client-side visibility
						// pre-check (unlike "Load Unpaid Invoices" above, which asks
						// can_load_unpaid_invoices first), but validate_invoice_mandate IS
						// gated server-side at HIGH (PROFILE_ONLY_LEVELS), so this was live
						// for any user who could actually reach it.
						frappe.model.set_value(inv.doctype, inv.name, 'mandate_sign_date', data.mandate_date);
					} else {
						frappe.model.set_value(inv.doctype, inv.name, 'status', 'Invalid');
						frappe.model.set_value(inv.doctype, inv.name, 'result_message', data.error);
					}
				}
			},
			// Not `error`: frappe skips it for a deadlock, a timed-out query and some 403s.
			// `always` runs for every outcome, and after `callback` (#4664).
			always(body) {
				processed++;
				frappe.show_progress(__('Validating'), processed, frm.doc.invoices.length);
				if (!succeeded) {
					// `_error_message` is frappe's own text for a permission error
					const reason = verenigingen.utils.getHttpErrorMessage(
						body?._error_message ? { message: body._error_message } : body,
						__('Unknown error')
					);
					failures.push(`${frappe.utils.escape_html(inv.invoice)}: ${frappe.utils.escape_html(reason)}`);
				}

				if (processed === frm.doc.invoices.length) {
					frappe.hide_progress();
					frm.refresh_field('invoices');
					add_batch_summary(frm);
					update_filter_counts(frm);
					if (failures.length) {
						frappe.msgprint({
							title: __('Validate Mandates'),
							message: `${__('{0} done, {1} failed', [
								processed - failures.length,
								failures.length
							])}<br><br>${failures.join('<br>')}`,
							indicator: 'orange'
						});
					}
				}
			}
		});
	});
}

function generate_sepa_file_dialog(frm) {
	const dialog = new frappe.ui.Dialog({
		title: __('Generate SEPA File'),
		fields: [
			{
				fieldname: 'collection_date',
				label: __('Collection Date'),
				fieldtype: 'Date',
				default: frm.doc.batch_date,
				reqd: 1,
				description: __('Date when payments will be collected')
			},
			{
				fieldname: 'test_mode',
				label: __('Test Mode'),
				fieldtype: 'Check',
				default: 0,
				description: __('Generate file in test mode (not for production use)')
			}
		],
		primary_action_label: __('Generate'),
		primary_action(values) {
			frm.set_value('batch_date', values.collection_date);

			frappe.call({
				method: 'generate_sepa_xml',
				doc: frm.doc,
				callback(r) {
					if (!r.exc) {
						frm.reload_doc();
						frappe.show_alert({
							message: __('SEPA file generated successfully'),
							indicator: 'green'
						});
						dialog.hide();
					}
				}
			});
		}
	});

	dialog.show();
}

function submit_to_bank_dialog(frm) {
	frappe.confirm(__('Are you sure you want to submit this batch to the bank? This action cannot be undone.'), () => {
		frappe.call({
			method: 'process_batch',
			doc: frm.doc,
			callback(r) {
				if (!r.exc) {
					frm.reload_doc();
					frappe.show_alert({
						message: __('Batch submitted to bank successfully'),
						indicator: 'blue'
					});
				}
			}
		});
	});
}

// The way back for a batch with a file (#4918). The server checks who may do it, and whether it still can.
function confirm_file_not_sent(frm) {
	frappe.confirm(
		__(
			'Are you sure that the SEPA file of {0} was not sent to the bank? The file is taken from the batch, and a new file can be made. If the bank does have the old file, members can be debited twice. Did you choose this by mistake? Then make the file again, do not send the new file, and submit and book the batch.',
			[frm.doc.name]
		),
		() => {
			frappe.call({
				method: 'verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch.sepa_file_was_not_sent',
				args: { batch_name: frm.doc.name, confirmed: 1 },
				freeze: true,
				callback() {
					frm.reload_doc();
				}
			});
		}
	);
}

// Cancelling a batch with a file (#4836). The server checks who may do it, and whether it still can.
function confirm_not_collected(frm) {
	frappe.confirm(
		__(
			'Are you sure that the bank will not collect the SEPA file of {0}, because it was withdrawn or refused there? If the bank does collect it, members can be debited twice. Did the bank return debits? Then choose No, and process the return on this batch.',
			[frm.doc.name]
		),
		() => {
			frappe.call({
				method: 'verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch.cancel_batch_not_collected',
				args: { batch_name: frm.doc.name, confirmed: 1 },
				freeze: true,
				callback() {
					frm.reload_doc();
				}
			});
		}
	);
}

function process_returns_dialog(frm) {
	const dialog = new frappe.ui.Dialog({
		title: __('Process Return File'),
		fields: [
			{
				fieldname: 'return_file',
				label: __('Return File (pain.002)'),
				fieldtype: 'Attach',
				reqd: 1,
				description: __('Upload the return file from your bank')
			}
		],
		primary_action_label: __('Process'),
		primary_action(values) {
			frappe.call({
				method: 'verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation.process_sepa_return_file',
				args: {
					// An Attach value is the uploaded File's URL, not its content (#3031)
					file_url: values.return_file,
					file_type: 'pain.002'
				},
				callback(r) {
					// Unwrap OperationResult format
					const data = unwrapOperationResult(r.message);
					if (data) {
						frappe.msgprint(__('Processed {0} of {1} returns', [data.processed, data.total]));
						frm.reload_doc();
						dialog.hide();
					}
				}
			});
		}
	});

	dialog.show();
}

function has_failed_row(frm, code) {
	return (frm.doc.invoices || []).some((inv) => inv.status === 'Failed' && inv.result_code === code);
}

// A payment could not be booked, so the batch is Failed or Partially Processed (#4836).
function has_failed_booking(frm) {
	return frm.doc.docstatus === 1 && frm.doc.status !== 'Rolled Back' && has_failed_row(frm, 'RJCT');
}

// Not after a return: that would book the returned row again (#4717).
function can_book_again(frm) {
	return has_failed_booking(frm) && !has_failed_row(frm, 'RETURNED');
}

function advise_after_failed_booking(frm) {
	if (!has_failed_booking(frm) || can_book_again(frm)) return;
	frm.set_intro(
		__(
			"Payments of this batch could not be booked, and the bank returned another debit. Did the bank collect the payments that could not be booked? Then book each of them by hand, with this batch in the field 'SEPA Batch' of the Payment Entry."
		),
		'orange'
	);
}

function mark_as_processed_dialog(frm) {
	// Show summary of what will happen
	const summary = calculate_batch_summary(frm);

	const dialog = new frappe.ui.Dialog({
		title: __('Mark Batch as Processed'),
		fields: [
			{
				fieldname: 'summary_html',
				fieldtype: 'HTML',
				options: `
                    <div class="alert alert-info">
                        <p>${__('This will create payment entries for all successful collections.')}</p>
                        <ul>
                            <li>${__('Ready for processing')}: <strong>${summary.ready_count}</strong> ${__('invoices')}</li>
                            <li>${__('Total amount')}: <strong>€${format_currency(summary.ready_amount)}</strong></li>
                        </ul>
                    </div>
                `
			},
			{
				fieldname: 'confirm',
				label: __('I confirm that the bank has processed this batch'),
				fieldtype: 'Check',
				reqd: 1
			}
		],
		primary_action_label: __('Process Payments'),
		primary_action(values) {
			if (!values.confirm) {
				return;
			}

			frappe.show_progress(__('Processing Payments'), 0, 100);

			frappe.call({
				method: 'verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch.mark_invoices_as_paid',
				args: { batch_name: frm.doc.name },
				callback(r) {
					if (!r.exc) {
						frm.reload_doc();
						// #2573: 0 means no NEW payment was created (rows already collected are
						// skipped); say so instead of closing silently or claiming success.
						frappe.msgprint(
							r.message
								? __('Successfully processed {0} payments', [r.message])
								: __(
										'No new payments were processed. Invoices already collected were skipped; check the invoice rows for any that failed.'
									)
						);
						dialog.hide();
					}
				},
				// callback runs on success only; a 403 or thrown error must not leave the dialog up
				always() {
					frappe.hide_progress();
				}
			});
		}
	});

	dialog.show();
}

function setup_realtime_updates(frm) {
	if (!frm.is_new()) {
		frappe.realtime.on(`dd_batch_update_${frm.doc.name}`, (data) => {
			if (data.message) {
				frappe.show_alert({
					message: data.message,
					indicator: data.indicator || 'blue'
				});
			}
			if (data.reload) {
				frm.reload_doc();
			}
		});
	}
}

function add_custom_styles() {
	if (!$('#dd-batch-custom-styles').length) {
		$('<style id="dd-batch-custom-styles">')
			.html(
				`
            .stat-card {
                background: #f8f9fa;
                border-radius: 8px;
                padding: 20px;
                text-align: center;
                margin-bottom: 15px;
                border: 1px solid #e9ecef;
                transition: all 0.3s ease;
            }
            .stat-card:hover {
                box-shadow: 0 2px 8px rgba(0,0,0,0.1);
            }
            .stat-card.success {
                border-left: 4px solid #28a745;
            }
            .stat-card.warning {
                border-left: 4px solid #ffc107;
            }
            .stat-label {
                color: #6c757d;
                font-size: 12px;
                text-transform: uppercase;
                letter-spacing: 0.5px;
                margin-bottom: 5px;
            }
            .stat-value {
                font-size: 24px;
                font-weight: 600;
                color: #212529;
            }
            .stat-subtitle {
                font-size: 14px;
                color: #6c757d;
                margin-top: 5px;
            }
            .invoice-filters {
                padding: 10px 0;
                border-bottom: 1px solid #e9ecef;
            }
            .filter-btn {
                margin-right: 10px;
            }
            .filter-btn.active {
                background-color: #007bff;
                color: white;
            }
            .dashboard-section {
                margin-bottom: 20px;
            }
        `
			)
			.appendTo('head');
	}
}

function format_currency(amount) {
	return new Intl.NumberFormat('nl-NL', {
		minimumFractionDigits: 2,
		maximumFractionDigits: 2
	}).format(amount || 0);
}

// Set field properties based on batch status
function set_field_properties(frm) {
	// Disable editing fields after generation or submission
	const is_generated =
		frm.doc.sepa_file_generated ||
		frm.doc.status === 'Generated' ||
		frm.doc.status === 'Submitted' ||
		frm.doc.status === 'Processed' ||
		(frm.doc.status === 'Partially Collected' && frm.doc.submitted_on);

	// Fields to disable when batch is generated/submitted
	const fields_to_disable = ['batch_date', 'batch_type', 'sequence_type', 'currency'];

	// Disable fields based on status
	fields_to_disable.forEach((field) => {
		frm.set_df_property(field, 'read_only', is_generated || frm.doc.docstatus === 1);
	});

	// The description is not in the file (#4918).
	frm.set_df_property('batch_description', 'read_only', frm.doc.docstatus !== 0);

	// Special handling for invoices table
	frm.set_df_property('invoices', 'read_only', is_generated || frm.doc.docstatus === 1);

	// Disable add row button for invoices if batch is generated/submitted
	if (is_generated || frm.doc.docstatus === 1) {
		frm.set_df_property('invoices', 'cannot_add_rows', true);
		frm.set_df_property('invoices', 'cannot_delete_rows', true);
	} else {
		frm.set_df_property('invoices', 'cannot_add_rows', false);
		frm.set_df_property('invoices', 'cannot_delete_rows', false);
	}
}
