/**
 * @fileoverview Membership form (#4855): an amended membership does not open as a cancelled one.
 *
 * The shipped controller is evaluated in a vm with the framework edge stubbed. `trigger` only accepts
 * events that have a handler.
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = fs.readFileSync(
	path.join(__dirname, '../../verenigingen/doctype/membership/membership.js'),
	'utf8'
);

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
