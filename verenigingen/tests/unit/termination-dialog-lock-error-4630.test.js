/**
 * @fileoverview The disciplinary termination dialog must become usable again after a lock error (#4630).
 *
 * For a QueryDeadlockError / QueryTimeoutError Frappe shows its own message and returns WITHOUT
 * calling the caller's `error()`; only `always()` runs. The shipped controller is evaluated in a vm
 * with the framework edge stubbed, and the dialog's own primary action is driven.
 *
 * Also here: a refusal (`{success: false, error}`) and a call that fails without a response (#4782), and
 * the request form that reloads after a failed execution (#4795).
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = fs.readFileSync(
	path.join(__dirname, '../../verenigingen/doctype/membership_termination_request/membership_termination_request.js'),
	'utf8'
);

function submitDisciplinaryDialog() {
	const state = { enabled: true, label: null, hidden: false, call: null, route: null, messages: [] };
	class Dialog {
		constructor(opts) {
			this.opts = opts;
			state.label = opts.primary_action_label;
			state.dialog = this;
		}
		show() {}
		hide() {
			state.hidden = true;
		}
		disable_primary_action() {
			state.enabled = false;
		}
		enable_primary_action() {
			state.enabled = true;
		}
		set_primary_action(label) {
			state.label = label;
		}
	}

	const ctx = {
		frappe: {
			ui: { form: { on: () => {} }, Dialog },
			user_roles: [],
			session: { user: 'x@example.com' },
			datetime: { get_today: () => '2026-12-24' },
			call: (opts) => {
				state.call = opts;
			},
			msgprint: (message) => {
				state.messages.push(message);
			},
			utils: { escape_html: (text) => String(text).replace(/</g, '&lt;').replace(/>/g, '&gt;') },
			set_route: (...route) => {
				state.route = route;
			}
		},
		__: (t) => t,
		$: () => ({ on: () => {} }),
		window: {},
		console
	};
	vm.createContext(ctx);
	vm.runInContext(SRC, ctx);
	ctx.frappe.membership_termination.show_dialog('M-1', 'Member One');
	state.dialog.opts.primary_action({
		termination_type: 'Expulsion',
		termination_reason: 'Reason',
		disciplinary_documentation: 'Statement',
		secondary_approver: 'y@example.com'
	});
	state.ctx = ctx;
	return state;
}

describe('Disciplinary termination dialog after the server call (#4630)', () => {
	test('control: the button is disabled while the request is created', () => {
		const state = submitDisciplinaryDialog();
		expect(state.call).not.toBeNull();
		expect(state.enabled).toBe(false);
		expect(state.label).toBe('Creating...');
	});

	test('a lock error, where Frappe calls only always(), leaves the dialog ready for a retry', () => {
		const state = submitDisciplinaryDialog();
		state.call.always({ exception: 'frappe.exceptions.QueryDeadlockError' });
		expect(state.enabled).toBe(true);
		expect(state.label).toBe('Create Termination Request');
		expect(state.hidden).toBe(false);
	});

	test('a created request closes the dialog and opens the request', () => {
		const state = submitDisciplinaryDialog();
		expect(state.hidden).toBe(false);
		const response = { message: { success: true, request_id: 'TERM-REQ-1' } };
		state.call.callback(response);
		expect(state.hidden).toBe(true);
		expect(state.route).toEqual(['Form', 'Membership Termination Request', 'TERM-REQ-1']);
	});
});

describe('Disciplinary termination dialog when no request was created (#4782)', () => {
	const FALLBACK = 'Failed to create termination request. Please try again.';

	function expectUsableDialog(state) {
		state.call.always();
		expect(state.hidden).toBe(false);
		expect(state.route).toBeNull();
		expect(state.enabled).toBe(true);
		expect(state.label).toBe('Create Termination Request');
	}

	test('a refusal shows the reason, escaped, and keeps the dialog open', () => {
		const state = submitDisciplinaryDialog();
		state.call.callback({ message: { success: false, error: 'Already pending for <b>Member</b>' } });
		expect(state.messages).toHaveLength(1);
		expect(state.messages[0].message).toBe('Already pending for &lt;b&gt;Member&lt;/b&gt;');
		expect(state.messages[0].indicator).toBe('red');
		expectUsableDialog(state);
	});

	test('a refusal without a reason still says that it failed', () => {
		const state = submitDisciplinaryDialog();
		state.call.callback({ message: { success: false, error: '' } });
		expect(state.messages.map((m) => m.message)).toEqual([FALLBACK]);
		expectUsableDialog(state);
	});

	test('control: a created request shows no failure message', () => {
		const state = submitDisciplinaryDialog();
		state.call.callback({ message: { success: true, request_id: 'TERM-REQ-1' } });
		expect(state.messages).toEqual([]);
	});

	// Frappe calls error() without an argument for a 403, 404, 500, 502, 504 and 508.
	test('a failed call without a response shows the fallback message', () => {
		const state = submitDisciplinaryDialog();
		state.call.error();
		expect(state.messages.map((m) => m.message)).toEqual([FALLBACK]);
		expectUsableDialog(state);
	});

	test.each([
		['submit_for_approval', [], 'Failed to submit request. Please try again.'],
		['approve_request', ['approved'], 'Failed to process approval. Please try again.'],
		['execute_termination', [], 'Failed to execute termination. Please try again or contact support.']
	])('the form button %s does the same', (button, args, fallback) => {
		const state = submitDisciplinaryDialog();
		state.ctx.frappe.confirm = (_question, yes) => yes();
		const outer_dialog = state.dialog;
		state.ctx[button]({ doc: { termination_type: 'Voluntary' } }, ...args);
		if (state.dialog !== outer_dialog) {
			state.dialog.opts.primary_action({ notes: '' });
		}
		expect(state.call.method).toBe(button);
		state.call.error();
		expect(state.messages.map((m) => m.message)).toEqual([fallback]);
	});
});

describe('The request form after pressing Execute (#4795)', () => {
	function pressExecute({ dirty = false } = {}) {
		const state = submitDisciplinaryDialog();
		state.ctx.frappe.confirm = (_question, yes) => yes();
		state.ctx.frappe.show_alert = () => {};
		const frm = { doc: {}, is_dirty: () => dirty, reload_doc: jest.fn(), refresh: jest.fn() };
		state.ctx.execute_termination(frm);
		return { call: state.call, frm };
	}

	// A lock error reaches only always(); a lost connection gives it null.
	test.each([
		['a refusal', { exc_type: 'ValidationError', exception: 'frappe.exceptions.ValidationError: x' }],
		['a lock error', { exc_type: 'QueryDeadlockError', exception: 'frappe.exceptions.QueryDeadlockError' }],
		['no response', null]
	])('reloads after %s, so that the next click is not refused as outdated', (_case, response) => {
		const { call, frm } = pressExecute();
		call.always(response);
		expect(frm.reload_doc).toHaveBeenCalledTimes(1);
	});

	test('does not throw away unsaved changes', () => {
		const { call, frm } = pressExecute({ dirty: true });
		call.always({ exc_type: 'ValidationError' });
		expect(frm.reload_doc).not.toHaveBeenCalled();
	});

	test('control: a successful execution refreshes the form as before', () => {
		const { call, frm } = pressExecute();
		const response = { message: { status: 'Executed' } };
		call.callback(response);
		call.always(response);
		expect(frm.refresh).toHaveBeenCalledTimes(1);
		expect(frm.reload_doc).not.toHaveBeenCalled();
	});
});
