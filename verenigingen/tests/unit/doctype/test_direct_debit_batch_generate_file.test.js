/**
 * @fileoverview Direct Debit Batch: "Generate SEPA File" makes the file from the saved batch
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
	length: 1
}));

describe('Direct Debit Batch: Generate SEPA File', () => {
	let batchHandlers;
	let original;
	let dialog;

	beforeAll(() => {
		const controllerPath =
			'/home/frappe/frappe-bench/apps/verenigingen/verenigingen/verenigingen_payments/doctype/direct_debit_batch/direct_debit_batch.js';
		batchHandlers = loadFrappeController(controllerPath)['Direct Debit Batch'];
	});

	beforeEach(() => {
		cleanupTestMocks();
		dialog = null;
		original = { call: global.frappe.call, msgprint: global.frappe.msgprint, Dialog: global.frappe.ui.Dialog };
		global.frappe.call = jest.fn();
		global.frappe.msgprint = jest.fn();
		global.frappe.ui.Dialog = jest.fn((options) => {
			dialog = { options, show: jest.fn(), hide: jest.fn() };
			return dialog;
		});
	});

	afterEach(() => {
		global.frappe.ui.Dialog = original.Dialog;
		global.frappe.call = original.call;
		global.frappe.msgprint = original.msgprint;
	});

	function pressed(dirty) {
		const frm = createMockForm({
			doc: {
				name: 'BATCH-1',
				doctype: 'Direct Debit Batch',
				docstatus: 1,
				batch_date: '2027-01-04',
				invoices: []
			}
		});
		frm.is_dirty = jest.fn(() => dirty);
		frm.set_value = jest.fn();
		frm.reload_doc = jest.fn();
		testFormEvent('Direct Debit Batch', 'generate_sepa_file', frm, { 'Direct Debit Batch': batchHandlers });
		return frm;
	}

	it('asks to save first when the form has changes', () => {
		pressed(true);
		expect(global.frappe.msgprint.mock.calls[0][0]).toContain('Save the batch first');
		expect(dialog).toBeNull();
		expect(global.frappe.call).not.toHaveBeenCalled();
	});

	it('sends the chosen date by itself and does not change the form', () => {
		const frm = pressed(false);
		expect(dialog.show).toHaveBeenCalled();
		dialog.options.primary_action({ collection_date: '2027-01-08' });
		expect(frm.set_value).not.toHaveBeenCalled();
		const call = global.frappe.call.mock.calls[0][0];
		expect(call.method).toBe('generate_sepa_xml');
		expect(call.doc).toBe(frm.doc);
		expect(call.args).toEqual({ collection_date: '2027-01-08' });
		call.callback({});
		expect(frm.reload_doc).toHaveBeenCalled();
		expect(dialog.hide).toHaveBeenCalled();
	});
});
