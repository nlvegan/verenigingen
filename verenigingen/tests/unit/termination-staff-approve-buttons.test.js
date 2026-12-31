/**
 * @fileoverview Membership Termination Request form: who is offered the Approve / Reject buttons
 * on a pending request. The server decides (TerminationApprovalService.validate_approver_permissions,
 * asked through can_current_user_approve); the form shows the buttons exactly when it answers yes.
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

const CAN_APPROVE =
	'verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request.can_current_user_approve';

/** Drive the shipped form's refresh; `answer` is what the server says (undefined = never answers). */
function refreshWith({
	status = 'Pending',
	answer,
	deferred = false,
	roles = [],
	secondary_approver = null,
	user = 'u@example.com'
}) {
	const handlers = {};
	const calls = [];
	const ctx = {
		frappe: {
			ui: { form: { on: (_dt, h) => Object.assign(handlers, h) } },
			user_roles: roles,
			session: { user },
			datetime: { get_today: () => '2026-12-31' },
			call: (opts) => {
				calls.push(opts);
				if (opts.method === CAN_APPROVE && answer !== undefined && !deferred)
					opts.callback({ message: answer });
			}
		},
		__: (t) => t,
		$: () => ({ on: () => {} }),
		window: {},
		console
	};
	vm.createContext(ctx);
	vm.runInContext(SRC, ctx);
	const labels = [];
	const readOnly = {};
	const frm = {
		doc: { name: 'MTR-1', status, member: 'M-1', secondary_approver },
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
		set_df_property: (f, p, v) => {
			if (f === 'requires_secondary_approval' && p === 'read_only') readOnly.value = v;
		}
	};
	handlers.refresh(frm);
	return { labels, calls, readOnly, frm, handlers };
}

describe('Approve / Reject buttons on a pending termination request', () => {
	test('the buttons appear when the server says the caller may approve', () => {
		const { labels } = refreshWith({ answer: true });
		expect(labels).toEqual(expect.arrayContaining(['Approve', 'Reject']));
	});

	test('the buttons stay away when the server says no', () => {
		const { labels } = refreshWith({ answer: false });
		expect(labels).not.toContain('Approve');
		expect(labels).not.toContain('Reject');
	});

	test('the answer wins over the roles the browser holds, both ways', () => {
		const admin_refused = refreshWith({ answer: false, roles: ['System Manager', 'Verenigingen Administrator'] });
		expect(admin_refused.labels).not.toContain('Approve');
		const plain_allowed = refreshWith({ answer: true, roles: ['Verenigingen Member'] });
		expect(plain_allowed.labels).toContain('Approve');
	});

	test('a named secondary approver gets the buttons only if the server says yes', () => {
		expect(refreshWith({ answer: false, secondary_approver: 'u@example.com' }).labels).not.toContain('Approve');
		expect(refreshWith({ answer: true, secondary_approver: 'u@example.com' }).labels).toContain('Approve');
	});

	test('it asks the server about this request', () => {
		const { calls } = refreshWith({ answer: false });
		expect(calls.filter((c) => c.method === CAN_APPROVE).map((c) => c.args)).toEqual([{ name: 'MTR-1' }]);
	});

	test.each(['Draft', 'Approved', 'Rejected', 'Executed', 'Cancelled'])(
		'no question is asked for a %s request',
		(status) => {
			const { calls, labels } = refreshWith({ status, answer: true });
			expect(calls.filter((c) => c.method === CAN_APPROVE)).toEqual([]);
			expect(labels).not.toContain('Approve');
		}
	);

	test('the role that may override the secondary approval requirement is unchanged', () => {
		expect(refreshWith({ answer: false, roles: ['Verenigingen Staff'] }).readOnly.value).toBe(true);
		expect(refreshWith({ answer: false, roles: ['Verenigingen Administrator'] }).readOnly.value).toBe(false);
	});

	test('an answer that arrives after the form moved to another state adds no buttons', () => {
		const { labels, calls, frm, handlers } = refreshWith({ answer: true, deferred: true });
		// the request is decided before the (slow) answer comes back, and the form refreshes
		frm.doc.status = 'Approved';
		handlers.refresh(frm);
		calls.filter((c) => c.method === CAN_APPROVE).forEach((c) => c.callback({ message: true }));
		expect(labels).not.toContain('Approve');
		expect(labels).not.toContain('Reject');
	});

	test('an answer that arrives while the form is still in the asked state adds the buttons', () => {
		const { labels, calls } = refreshWith({ answer: true, deferred: true });
		calls.filter((c) => c.method === CAN_APPROVE).forEach((c) => c.callback({ message: true }));
		expect(labels).toEqual(expect.arrayContaining(['Approve', 'Reject']));
	});
});
