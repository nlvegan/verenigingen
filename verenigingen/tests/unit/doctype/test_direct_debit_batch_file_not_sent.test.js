/**
 * @fileoverview Direct Debit Batch: a batch with a SEPA file is fixed, and "The file was not sent to the bank" (#4918)
 */

/* global describe, it, expect, jest, beforeEach, afterEach, beforeAll */

const { setupTestMocks, cleanupTestMocks, createMockForm } = require('../../setup/frappe-mocks');
const { loadFrappeController, testFormEvent } = require('../../setup/controller-loader');

setupTestMocks();

global.$ = jest.fn(() => ({
	appendTo: jest.fn(() => global.$()),
	find: jest.fn(() => global.$()),
	prepend: jest.fn(),
	on: jest.fn(),
	text: jest.fn(),
	length: 1
}));

const NOT_SENT = 'The file was not sent to the bank';

describe('Direct Debit Batch with a SEPA file (#4918)', () => {
	let batchHandlers;
	let original;

	beforeAll(() => {
		const controllerPath =
			'/home/frappe/frappe-bench/apps/verenigingen/verenigingen/verenigingen_payments/doctype/direct_debit_batch/direct_debit_batch.js';
		batchHandlers = loadFrappeController(controllerPath)['Direct Debit Batch'];
	});

	beforeEach(() => {
		cleanupTestMocks();
		original = { call: global.frappe.call, confirm: global.frappe.confirm };
		global.frappe.call = jest.fn(({ method, callback }) => {
			if (callback && method.endsWith('can_load_unpaid_invoices')) callback({ message: true });
		});
		global.frappe.confirm = jest.fn();
	});

	afterEach(() => {
		Object.assign(global.frappe, original);
	});

	function refreshed(fields) {
		const frm = createMockForm({
			doc: {
				name: 'BATCH-4918',
				doctype: 'Direct Debit Batch',
				docstatus: 0,
				status: 'Draft',
				sepa_file_generated: 1,
				invoices: [],
				...fields
			}
		});
		frm.dashboard.set_headline_alert = jest.fn();
		frm.fields_dict = { invoices: { wrapper: global.$() } };
		testFormEvent('Direct Debit Batch', 'refresh', frm, { 'Direct Debit Batch': batchHandlers });
		return frm;
	}

	const labels = (frm) => frm.add_custom_button.mock.calls.map((call) => call[0]);

	function readOnly(frm, field) {
		const calls = frm.set_df_property.mock.calls.filter((call) => call[0] === field && call[1] === 'read_only');
		return Boolean(calls[calls.length - 1][2]);
	}

	it('shows the button while the file may still be at the association', () => {
		expect(labels(refreshed({}))).toContain(NOT_SENT);
		expect(labels(refreshed({ docstatus: 1, status: 'Generated' }))).toContain(NOT_SENT);
	});

	it('does not show it without a file, after the submit to the bank, or on a cancelled batch', () => {
		expect(labels(refreshed({ sepa_file_generated: 0 }))).not.toContain(NOT_SENT);
		expect(labels(refreshed({ docstatus: 1, submitted_on: '2026-12-26 10:00:00' }))).not.toContain(NOT_SENT);
		expect(labels(refreshed({ docstatus: 2 }))).not.toContain(NOT_SENT);
	});

	it('does not offer to change the rows, whatever the status is', () => {
		const fixed = refreshed({});
		expect(labels(fixed)).not.toContain('Load Unpaid Invoices');
		expect(labels(fixed)).not.toContain('Validate Mandates');
		expect(readOnly(fixed, 'invoices')).toBe(true);
		expect(readOnly(fixed, 'batch_date')).toBe(true);

		const free = refreshed({ sepa_file_generated: 0 });
		expect(labels(free)).toContain('Load Unpaid Invoices');
		expect(labels(free)).toContain('Validate Mandates');
		expect(readOnly(free, 'invoices')).toBe(false);
	});

	it('lets staff change the description of a draft', () => {
		expect(readOnly(refreshed({}), 'batch_description')).toBe(false);
		expect(readOnly(refreshed({ docstatus: 1, status: 'Generated' }), 'batch_description')).toBe(true);
	});

	it('shows the total of the rows that are in the file', () => {
		const invoices = [
			{ amount: 25, iban: 'NL1', mandate_reference: 'M1', status: 'Pending' },
			{ amount: 25, iban: 'NL2', mandate_reference: 'M2', status: 'Failed', result_code: 'NOT_IN_FILE' }
		];
		const shown = (fields) => {
			const frm = refreshed({ invoices, ...fields });
			return frm.dashboard.set_headline_alert.mock.calls[0][0];
		};
		expect(shown({})).toContain('€25,00');
		expect(shown({})).not.toContain('€50,00');
		expect(shown({ sepa_file_generated: 0 })).toContain('€50,00');
	});

	describe('Cancel (#4836)', () => {
		function cancel(fields) {
			const frm = refreshed({ docstatus: 1, status: 'Submitted', ...fields });
			global.frappe.call.mockClear();
			global.frappe.validated = true;
			testFormEvent('Direct Debit Batch', 'before_cancel', frm, { 'Direct Debit Batch': batchHandlers });
			return frm;
		}

		it('asks whether the bank will collect the file, and cancels after yes', () => {
			for (const fields of [{}, { sepa_file_generated: 0, submitted_on: '2026-12-26 10:00:00' }]) {
				global.frappe.confirm.mockClear();
				const frm = cancel(fields);
				expect(global.frappe.validated).toBe(false);
				expect(global.frappe.call).not.toHaveBeenCalled();

				const [question, yes] = global.frappe.confirm.mock.calls[0];
				expect(question).toContain('the bank will not collect');
				expect(question).toContain('process the return');
				yes();
				const request = global.frappe.call.mock.calls[0][0];
				expect(request.method).toBe(
					'verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch.cancel_batch_not_collected'
				);
				expect(request.args).toEqual({ batch_name: 'BATCH-4918', confirmed: 1 });
				request.callback({});
				expect(frm.reload_doc).toHaveBeenCalled();
			}
		});

		it('leaves a batch without a file, or a rolled back one, to the standard cancel', () => {
			for (const fields of [{ sepa_file_generated: 0 }, { status: 'Rolled Back' }]) {
				cancel(fields);
				expect(global.frappe.validated).toBe(true);
				expect(global.frappe.confirm).not.toHaveBeenCalled();
			}
		});
	});

	it('offers "Mark as Processed" again when a booking failed, but not after a return (#4836)', () => {
		const offered = (status, ...codes) =>
			labels(
				refreshed({
					docstatus: 1,
					status,
					submitted_on: '2026-12-26 10:00:00',
					invoices: codes.map((result_code) => ({
						amount: 25,
						status: result_code === 'PDNG' ? 'Successful' : 'Failed',
						result_code
					}))
				})
			).includes('Mark as Processed');
		expect(offered('Failed', 'RJCT')).toBe(true);
		expect(offered('Partially Processed', 'PDNG', 'RJCT')).toBe(true);
		expect(offered('Failed', 'RJCT', 'RETURNED')).toBe(false); // it would book the returned row again
		expect(offered('Failed', 'RETURNED')).toBe(false);
		expect(offered('Rolled Back', 'RJCT')).toBe(false);
	});

	it('says how to book by hand when a booking failed and another debit was returned (#4836)', () => {
		const advice = (...codes) => {
			const frm = refreshed({
				docstatus: 1,
				status: 'Failed',
				invoices: codes.map((result_code) => ({ amount: 25, status: 'Failed', result_code }))
			});
			return frm.set_intro.mock.calls.map((call) => call[0]).join();
		};
		expect(advice('RJCT', 'RETURNED')).toContain("'SEPA Batch'");
		expect(advice('RJCT')).toBe('');
		expect(advice('RETURNED')).toBe('');
	});

	it('asks for a confirmation first, and then reloads the batch', () => {
		const frm = refreshed({});
		const [, click] = frm.add_custom_button.mock.calls.find((call) => call[0] === NOT_SENT);
		global.frappe.call.mockClear();
		click();
		expect(global.frappe.call).not.toHaveBeenCalled();

		const [question, yes] = global.frappe.confirm.mock.calls[0];
		expect(question).toContain('was not sent to the bank?');
		expect(question).toContain('do not send the new file');
		yes();
		const request = global.frappe.call.mock.calls[0][0];
		expect(request.method).toBe(
			'verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch.sepa_file_was_not_sent'
		);
		expect(request.args).toEqual({ batch_name: 'BATCH-4918', confirmed: 1 });
		expect(frm.reload_doc).not.toHaveBeenCalled();
		request.callback({});
		expect(frm.reload_doc).toHaveBeenCalled();
	});
});
