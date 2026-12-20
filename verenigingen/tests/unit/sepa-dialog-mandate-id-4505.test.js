/**
 * @fileoverview #4505: the staff "create SEPA mandate" dialog must not mint a mandate id.
 *
 * Maintainer ruling (2026-12-18): the dialog sends an EMPTY mandate_id and the server's
 * #4031 allocator assigns it; the dialog then shows the id the server allocated. The old
 * dialog pre-filled the retired `M-<member>-<YYYYMMDD>-<random>` format (generateMandateReference).
 *
 * Drives the REAL create_sepa_mandate_with_dialog and create_mandate_with_values from
 * sepa-utils.js (evaluated, the module has no exports). Only the framework edge is stubbed:
 * frappe.confirm / frappe.ui.Dialog (captured), frappe.call (the network) and frappe.show_alert.
 */

const fs = require('fs');
const path = require('path');

const SOURCE = path.join(__dirname, '../../public/js/member/js_modules/sepa-utils.js');

global.frappe = global.frappe || {};
global.frappe.provide = function provide(p) {
	let obj = global;
	for (const part of p.split('.')) {
		obj[part] = obj[part] || {};
		obj = obj[part];
	}
	return obj;
};
require('../../public/js/utils/operation-result-helpers.js');

function loadSepaUtils() {
	const source = fs.readFileSync(SOURCE, 'utf8');
	// The shipped file is plain browser JS (no module system), so evaluating it is the
	// only way to drive the real functions.
	// eslint-disable-next-line no-new-func
	const factory = new Function(
		'frappe',
		'window',
		'$',
		'__',
		'verenigingen',
		`${source}\nreturn { create_sepa_mandate_with_dialog, create_mandate_with_values };`
	);
	return factory(
		global.frappe,
		window,
		global.$,
		(s, args) => (args ? s.replace(/\{(\d+)\}/g, (_, i) => args[i]) : s),
		global.verenigingen
	);
}

const ALLOCATED_ID = 'MANDATE-26-12-0042';

/** Open the dialog as a user would, accept every default, press "Create Mandate". */
function openDialogAndSubmit(createResponse) {
	const calls = [];
	const alerts = [];
	let dialogConfig = null;
	global.frappe.show_alert = jest.fn((opts) => alerts.push(typeof opts === 'string' ? { message: opts } : opts));
	global.frappe.msgprint = jest.fn();
	global.frappe.datetime = { get_today: () => '2026-12-19' };
	global.frappe.confirm = (message, yes) => yes();
	global.frappe.ui = {
		Dialog: function Dialog(config) {
			dialogConfig = config;
			this.fields_dict = { iban: { df: {} } };
			this.show = () => {};
			this.hide = () => {};
			this.get_value = () => '';
		}
	};
	global.frappe.call = jest.fn((opts) => {
		calls.push(opts);
		if (opts.method.endsWith('validate_mandate_creation')) {
			opts.callback({ message: { success: true, valid: true } });
		} else {
			opts.callback({ message: createResponse });
		}
	});
	window.IBANValidator = undefined;
	const frm = {
		doc: { name: 'Assoc-Member-1', member_id: 'MEM-1', full_name: 'Test Member', iban: 'NL91ABNA0417164300' },
		reload_doc() {},
		set_value() {}
	};
	jest.useFakeTimers();
	loadSepaUtils().create_sepa_mandate_with_dialog(frm);
	// What the user would submit having touched nothing: every field's default.
	const values = {};
	dialogConfig.fields.forEach((f) => {
		if (f.fieldname) {
			values[f.fieldname] = f.default;
		}
	});
	dialogConfig.primary_action(values);
	jest.runAllTimers();
	jest.useRealTimers();
	return { calls, alerts, dialogConfig };
}

describe('SEPA mandate dialog sends no mandate id (#4505)', () => {
	const response = { success: true, valid: true, mandate_id: ALLOCATED_ID, mandate_name: 'SM-1' };

	test('the dialog has no mandate id field to pre-fill', () => {
		const { dialogConfig } = openDialogAndSubmit(response);
		expect(dialogConfig.fields.map((f) => f.fieldname)).not.toContain('mandate_id');
	});

	test('create_and_link_mandate_enhanced is called with an empty mandate id', () => {
		const { calls } = openDialogAndSubmit(response);
		const create = calls.find((c) => c.method.endsWith('create_and_link_mandate_enhanced'));
		expect(create).toBeDefined();
		expect(create.args.mandate_id).toBe('');
		// and nothing in the legacy retired shape goes out on either call
		calls.forEach((c) => expect(JSON.stringify(c.args)).not.toMatch(/"M-[^"]*-\d{8}-\d{3}"/));
	});

	test('validate_mandate_creation also gets the empty id', () => {
		const { calls } = openDialogAndSubmit(response);
		const validate = calls.find((c) => c.method.endsWith('validate_mandate_creation'));
		expect(validate.args.mandate_id).toBe('');
	});

	test('the success alert shows the id the server allocated', () => {
		const { alerts } = openDialogAndSubmit(response);
		const created = alerts.find((a) => /created/.test(a.message));
		expect(created.message).toContain(ALLOCATED_ID);
		expect(created.indicator).toBe('green');
	});

	test('the warning alert shows the allocated id too', () => {
		const { alerts } = openDialogAndSubmit({ ...response, warnings: ['Second step failed'] });
		const created = alerts.find((a) => /created with warnings/.test(a.message));
		expect(created.message).toContain(ALLOCATED_ID);
	});

	test('generateMandateReference is gone', () => {
		const source = fs.readFileSync(SOURCE, 'utf8');
		expect(source).not.toMatch(/generateMandateReference/);
	});
});
