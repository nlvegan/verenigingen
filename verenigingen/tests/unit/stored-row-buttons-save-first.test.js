/**
 * @fileoverview Buttons whose server action works on the STORED document ask for a save first.
 *
 * The action reloads the saved row before it decides or writes, so unsaved edits would be dropped
 * and `reload_doc` would clear them from the screen. Each real button handler must stop BEFORE any
 * confirm / prompt / dialog / call when the form is dirty, and proceed when it is clean.
 * The tests drive the real controllers' `refresh` handlers and press the buttons they register.
 */

/* global describe, it, expect, beforeAll, beforeEach */

const fs = require('fs');
const path = require('path');
const { setupTestMocks, cleanupTestMocks, createMockForm } = require('../setup/frappe-mocks');
const { loadFrappeController } = require('../setup/controller-loader');

setupTestMocks();
require('../../public/js/utils/saved-form-guard.js');

const realGuard = global.verenigingen.utils.requireSavedForm;

const MIJNROOD = 'verenigingen/mijnrood_sync/doctype';
const CONTROLLERS = {
	event: [`${MIJNROOD}/mijnrood_sync_event/mijnrood_sync_event.js`, 'MijnRood Sync Event'],
	settings: [`${MIJNROOD}/mijnrood_sync_settings/mijnrood_sync_settings.js`, 'MijnRood Sync Settings'],
	expulsion: [
		'verenigingen/verenigingen/doctype/expulsion_report_entry/expulsion_report_entry.js',
		'Expulsion Report Entry'
	],
	agreement: [
		'verenigingen/verenigingen/doctype/periodic_donation_agreement/periodic_donation_agreement.js',
		'Periodic Donation Agreement'
	],
	ponto: ['verenigingen/verenigingen_payments/doctype/ponto_settings/ponto_settings.js', 'Ponto Settings']
};

// The agreement form script registers the same doctype twice; the loader keeps only the last
// registration, so collect every registration's `refresh` instead.
function loadAllHandlers(file, doctype) {
	const regs = [];
	const fakeFrappe = {
		...global.frappe,
		ui: { ...global.frappe.ui, form: { on: (dt, h) => dt === doctype && regs.push(h) } }
	};
	const src = fs.readFileSync(path.join(__dirname, '..', '..', '..', file), 'utf8');
	new Function('frappe', src)(fakeFrappe); // eslint-disable-line no-new-func
	return { refresh: (frm) => regs.forEach((h) => h.refresh && h.refresh(frm)) };
}

function buttonsOf(key, doc, dirty) {
	const [file, doctype] = CONTROLLERS[key];
	const handlers = key === 'agreement' ? loadAllHandlers(file, doctype) : loadFrappeController(file)[doctype];
	const frm = createMockForm({ doc: { doctype, ...doc } });
	const buttons = {};
	frm.add_custom_button = jest.fn((label, cb) => {
		buttons[label] = cb;
		return { addClass: jest.fn() };
	});
	frm.is_dirty = jest.fn(() => dirty);
	frm.reload_doc = jest.fn();
	frm.refresh = jest.fn();
	frm.call = jest.fn();
	handlers.refresh(frm);
	global.frappe.call.mockClear(); // refresh itself loads read-only lookups
	return { frm, buttons, handlers };
}

describe('saved-form-guard', () => {
	it('lets a clean form through and tells the user to save a dirty one', () => {
		global.frappe.msgprint = jest.fn();
		expect(realGuard({ is_dirty: () => false })).toBe(true);
		expect(global.frappe.msgprint).not.toHaveBeenCalled();
		expect(realGuard({ is_dirty: () => true })).toBe(false);
		expect(global.frappe.msgprint).toHaveBeenCalledTimes(1);
		expect(global.frappe.msgprint.mock.calls[0][0].message).toMatch(/Save the form first/);
	});
});

describe('Stored-row buttons ask for a save first', () => {
	beforeAll(() => {
		expect(typeof realGuard).toBe('function');
	});

	beforeEach(() => {
		cleanupTestMocks();
		global.verenigingen.utils.requireSavedForm = realGuard;
		global.frappe.msgprint = jest.fn();
		global.frappe.call = jest.fn();
		global.frappe.confirm = jest.fn((message, cb) => cb && cb());
		global.frappe.prompt = jest.fn((fields, cb) => cb && cb({ reversal_reason: 'because' }));
		global.frappe.ui = global.frappe.ui || {};
		global.frappe.ui.Dialog = jest.fn(() => ({ show: jest.fn(), hide: jest.fn() }));
		global.verenigingen.suppressPasswordAutofill = jest.fn();
	});

	const noSideEffect = () => {
		expect(global.frappe.msgprint).toHaveBeenCalledTimes(1);
		expect(global.frappe.confirm).not.toHaveBeenCalled();
		expect(global.frappe.prompt).not.toHaveBeenCalled();
		expect(global.frappe.ui.Dialog).not.toHaveBeenCalled();
		expect(global.frappe.call).not.toHaveBeenCalled();
	};
	const calledMethods = () => global.frappe.call.mock.calls.map((c) => c[0].method);

	const CASES = [
		['event', { status: 'Pending' }, 'Approve', 'approve'],
		['event', { status: 'Pending' }, 'Reject', 'reject'],
		['event', { status: 'Pending' }, 'Ignore', 'ignore_event'],
		['event', { status: 'Pending' }, 'Approve & Apply', 'approve_and_apply'],
		['settings', { status_mapping: [], role_mapping: [] }, 'First-time setup', 'first_time_setup'],
		['expulsion', { status: 'Active' }, 'Reverse Expulsion', 'reverse_expulsion'],
		['agreement', { status: 'Active' }, 'Cancel Agreement', null]
	];

	CASES.forEach(([key, doc, label, method]) => {
		it(`${label} on ${key}: dirty form -> message and nothing else`, () => {
			const { buttons } = buttonsOf(key, doc, true);
			expect(buttons[label]).toBeDefined();
			buttons[label]();
			noSideEffect();
		});

		it(`${label} on ${key}: clean form -> goes ahead`, () => {
			const { buttons } = buttonsOf(key, doc, false);
			buttons[label]();
			expect(global.frappe.msgprint).not.toHaveBeenCalled();
			if (method) {
				expect(calledMethods()).toContain(method);
			} else {
				expect(global.frappe.ui.Dialog).toHaveBeenCalledTimes(1);
			}
		});
	});

	it('Load Defaults (both tables) on settings: dirty -> message, clean -> call', () => {
		for (const dirty of [true, false]) {
			global.frappe.call = jest.fn();
			global.frappe.msgprint = jest.fn();
			const [file, doctype] = CONTROLLERS.settings;
			const handlers = loadFrappeController(file)[doctype];
			const frm = createMockForm({ doc: { doctype, status_mapping: [], role_mapping: [] } });
			const presses = [];
			frm.add_custom_button = jest.fn((label, cb) => {
				if (label === 'Load Defaults') {
					presses.push(cb);
				}
				return { addClass: jest.fn() };
			});
			frm.is_dirty = jest.fn(() => dirty);
			frm.reload_doc = jest.fn();
			handlers.refresh(frm);
			global.frappe.call.mockClear();
			global.frappe.msgprint.mockClear();
			expect(presses).toHaveLength(2);
			presses.forEach((press) => press());
			const methods = global.frappe.call.mock.calls.map((c) => c[0].method);
			if (dirty) {
				expect(methods).toEqual([]);
				expect(global.frappe.msgprint).toHaveBeenCalledTimes(2);
			} else {
				expect(methods).toEqual(['populate_default_status_mapping', 'populate_default_role_mapping']);
			}
		}
	});

	it('Refresh Status from Ponto: dirty -> message and no call, clean -> call', () => {
		for (const dirty of [true, false]) {
			global.frappe.msgprint = jest.fn();
			const { frm, handlers } = buttonsOf('ponto', {}, dirty);
			frm.call = jest.fn();
			handlers.refresh_status_button(frm);
			if (dirty) {
				expect(frm.call).not.toHaveBeenCalled();
				expect(global.frappe.msgprint).toHaveBeenCalledTimes(1);
			} else {
				expect(frm.call.mock.calls[0][0].method).toBe('refresh_user_info');
			}
		}
	});
});

describe('the save-first guard is loaded in the desk', () => {
	it('hooks/assets.py lists saved-form-guard.js in app_include_js', () => {
		const assets = fs.readFileSync(path.join(__dirname, '..', '..', 'hooks', 'assets.py'), 'utf8');
		const [, desk_scripts] = assets.match(/^app_include_js = \[$([\s\S]*?)^\]$/m);
		expect(desk_scripts).toMatch(/^\s*"\/assets\/verenigingen\/js\/utils\/saved-form-guard\.js",$/m);
	});
});
