/**
 * @fileoverview The disciplinary termination dialog must become usable again after a lock error (#4630).
 *
 * For a QueryDeadlockError / QueryTimeoutError Frappe shows its own message and returns WITHOUT
 * calling the caller's `error()`; only `always()` runs. The shipped controller is evaluated in a vm
 * with the framework edge stubbed, and the dialog's own primary action is driven.
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = fs.readFileSync(
	path.join(__dirname, '../../verenigingen/doctype/membership_termination_request/membership_termination_request.js'),
	'utf8'
);

function submitDisciplinaryDialog() {
	const state = { enabled: true, label: null, hidden: false, call: null, route: null };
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
			msgprint: () => {},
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
