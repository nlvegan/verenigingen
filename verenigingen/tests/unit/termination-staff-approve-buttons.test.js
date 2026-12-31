/**
 * @fileoverview Membership Termination Request form: who is offered the Approve / Reject buttons
 * on a pending request. Staff may approve any member's request (the server decides in
 * TerminationApprovalService.validate_approver_permissions), so the form must show them the buttons.
 *
 * The shipped controller is evaluated in a vm with the framework edge stubbed; the form's own
 * `refresh` handler is driven.
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = fs.readFileSync(
	path.join(__dirname, '../../verenigingen/doctype/membership_termination_request/membership_termination_request.js'),
	'utf8'
);

function buttonsFor(roles, { user = 'u@example.com', secondary_approver = null } = {}) {
	const handlers = {};
	const ctx = {
		frappe: {
			ui: { form: { on: (_dt, h) => Object.assign(handlers, h) } },
			user_roles: roles,
			session: { user },
			datetime: { get_today: () => '2026-12-31' }
		},
		__: (t) => t,
		$: () => ({ on: () => {} }),
		window: {},
		console
	};
	vm.createContext(ctx);
	vm.runInContext(SRC, ctx);
	const labels = [];
	const frm = {
		doc: { status: 'Pending', member: 'M-1', secondary_approver },
		is_new: () => false,
		page: { set_indicator: () => {} },
		clear_custom_buttons: () => {},
		add_custom_button: (label) => {
			labels.push(label);
			return { addClass: () => {} };
		},
		toggle_display: () => {},
		toggle_reqd: () => {},
		set_value: () => {},
		set_query: () => {},
		set_df_property: () => {}
	};
	handlers.refresh(frm);
	return labels;
}

describe('Approve / Reject buttons on a pending termination request', () => {
	test.each([['Verenigingen Staff'], ['Verenigingen Administrator'], ['System Manager']])(
		'%s is offered both buttons',
		(role) => {
			expect(buttonsFor(['Verenigingen Member', role])).toEqual(expect.arrayContaining(['Approve', 'Reject']));
		}
	);

	test('a user with no approver role is offered neither', () => {
		const labels = buttonsFor(['Verenigingen Member', 'Verenigingen Treasurer']);
		expect(labels).not.toContain('Approve');
		expect(labels).not.toContain('Reject');
	});

	test('the named secondary approver is still offered both', () => {
		const labels = buttonsFor(['Verenigingen Member'], { secondary_approver: 'u@example.com' });
		expect(labels).toEqual(expect.arrayContaining(['Approve', 'Reject']));
	});

	test('staff do not gain the right to override the secondary approval requirement', () => {
		const handlers = {};
		const ctx = {
			frappe: {
				ui: { form: { on: (_dt, h) => Object.assign(handlers, h) } },
				user_roles: ['Verenigingen Staff'],
				session: { user: 'u@example.com' },
				datetime: { get_today: () => '2026-12-31' }
			},
			__: (t) => t,
			$: () => ({ on: () => {} }),
			window: {},
			console
		};
		vm.createContext(ctx);
		vm.runInContext(SRC, ctx);
		const readOnly = {};
		const frm = {
			doc: { status: 'Pending', member: 'M-1' },
			is_new: () => false,
			page: { set_indicator: () => {} },
			clear_custom_buttons: () => {},
			add_custom_button: () => ({ addClass: () => {} }),
			toggle_display: () => {},
			toggle_reqd: () => {},
			set_value: () => {},
			set_query: () => {},
			set_df_property: (f, p, v) => {
				if (f === 'requires_secondary_approval' && p === 'read_only') readOnly.value = v;
			}
		};
		handlers.refresh(frm);
		expect(readOnly.value).toBe(true);
	});
});
