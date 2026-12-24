/**
 * @fileoverview Membership form (#4854, #4855): a new start date clears the renewal date, which the
 * server calculates on save, and an amended membership does not open as a cancelled one.
 *
 * The shipped controller is evaluated in a vm with the framework edge stubbed. `trigger` only accepts
 * events that have a handler: the form used to trigger one that did not exist.
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = fs.readFileSync(path.join(__dirname, '../../verenigingen/doctype/membership/membership.js'), 'utf8');

function openForm(doc, isNew = false) {
	const handlers = {};
	const ctx = {
		frappe: { ui: { form: { on: (_dt, h) => Object.assign(handlers, h) } } },
		__: (t) => t,
		console
	};
	vm.createContext(ctx);
	vm.runInContext(SRC, ctx);
	const frm = {
		doc,
		is_new: () => isNew,
		set_value(field, value) {
			Object.assign(doc, typeof field === 'object' ? field : { [field]: value });
		},
		trigger(event) {
			if (!handlers[event]) throw new Error(`no handler for ${event}`);
			return handlers[event](frm);
		}
	};
	return frm;
}

const DATES = { start_date: '2028-02-01', renewal_date: '2027-12-24', commitment_end_date: '2027-12-24' };

describe('Membership start date (#4854)', () => {
	test('a new start date on a draft clears the renewal date of the old one', () => {
		const frm = openForm({ docstatus: 0, ...DATES });
		frm.trigger('start_date');
		expect(frm.doc.renewal_date).toBeNull();
		expect(frm.doc.start_date).toBe('2028-02-01');
		// Can be one that was agreed apart; the server knows whether it belongs to the old start date.
		expect(frm.doc.commitment_end_date).toBe('2027-12-24');
	});

	test('an unsaved copy also drops the commitment of the membership it was copied from', () => {
		const frm = openForm({ docstatus: 0, ...DATES }, true);
		frm.trigger('start_date');
		expect(frm.doc.renewal_date).toBeNull();
		expect(frm.doc.commitment_end_date).toBeNull();
	});

	test('an unsaved amendment leaves the commitment to the server, as a draft does', () => {
		const frm = openForm({ docstatus: 0, amended_from: 'MEMB-1', ...DATES }, true);
		frm.trigger('start_date');
		expect(frm.doc.renewal_date).toBeNull();
		expect(frm.doc.commitment_end_date).toBe('2027-12-24');
	});

	test('a submitted membership keeps its dates', () => {
		const frm = openForm({ docstatus: 1, ...DATES });
		frm.trigger('start_date');
		expect(frm.doc).toEqual({ docstatus: 1, ...DATES });
	});
});

describe('Amended membership (#4855)', () => {
	const CANCELLED = {
		status: 'Cancelled',
		cancellation_date: '2026-12-24',
		cancellation_type: 'Immediate',
		cancellation_reason: 'By mistake'
	};

	test('opens as a draft without the cancellation', () => {
		const frm = openForm({ docstatus: 0, amended_from: 'MEMB-1', ...CANCELLED }, true);
		frm.trigger('onload');
		expect(frm.doc).toEqual({
			docstatus: 0,
			amended_from: 'MEMB-1',
			status: 'Draft',
			cancellation_date: null,
			cancellation_type: null,
			cancellation_reason: null
		});
	});

	test.each([
		['the cancelled membership itself', { docstatus: 2, ...CANCELLED }, false],
		['a saved amendment', { docstatus: 0, amended_from: 'MEMB-1', ...CANCELLED }, false],
		['a new membership that is no amendment', { docstatus: 0, ...CANCELLED }, true]
	])('%s is left alone', (_name, doc, isNew) => {
		const frm = openForm({ ...doc }, isNew);
		frm.trigger('onload');
		expect(frm.doc).toEqual(doc);
	});
});
