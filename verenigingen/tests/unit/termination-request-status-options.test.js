/**
 * @fileoverview Membership Termination Request form: the status dropdown must not offer the
 * states the server's status guard (#3997) refuses to set by hand (issue #4254).
 *
 * The shipped controller is evaluated in a vm with the framework edge stubbed; the form's own
 * `refresh` handler is driven, so the test fails if the handler stops limiting the options.
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = fs.readFileSync(
	path.join(__dirname, '../../verenigingen/doctype/membership_termination_request/membership_termination_request.js'),
	'utf8'
);

function loadHandlers(user = 'x@example.com') {
	const handlers = {};
	const ctx = {
		frappe: {
			ui: { form: { on: (_dt, h) => Object.assign(handlers, h) } },
			user_roles: [],
			session: { user },
			datetime: { get_today: () => '2026-12-15' },
			call: () => {}
		},
		__: (t) => t,
		$: () => ({ on: () => {} }),
		window: {},
		console
	};
	vm.createContext(ctx);
	vm.runInContext(SRC, ctx);
	return handlers;
}

function offeredFor(status, user) {
	const handlers = loadHandlers(user);
	const options = {};
	const addBtn = () => ({ addClass: () => {} });
	const frm = {
		doc: { status, member: 'M-1' },
		is_new: () => false,
		page: { set_indicator: () => {} },
		clear_custom_buttons: () => {},
		add_custom_button: addBtn,
		toggle_display: () => {},
		toggle_reqd: () => {},
		set_value: () => {},
		set_query: () => {},
		set_df_property: (field, prop, val) => {
			if (field === 'status' && prop === 'options') options.value = val;
		}
	};
	handlers.refresh(frm);
	return options.value ? options.value.split('\n') : null;
}

describe('Membership Termination Request status options (#4254)', () => {
	test.each(['Draft', 'Pending', 'Rejected', 'Cancelled'])('%s form offers no protected state', (status) => {
		const offered = offeredFor(status);
		expect(offered).not.toContain('Approved');
		expect(offered).not.toContain('Executed');
	});

	test.each(['Draft', 'Pending', 'Rejected', 'Cancelled'])('%s form still offers every hand-set state', (status) => {
		expect(offeredFor(status)).toEqual(expect.arrayContaining(['Draft', 'Pending', 'Rejected', 'Cancelled']));
	});

	test.each(['Approved', 'Executed'])('a %s form keeps its own value listed', (status) => {
		expect(offeredFor(status)).toContain(status);
	});

	test('an Approved form does not offer Executed', () => {
		expect(offeredFor('Approved')).not.toContain('Executed');
	});

	test('Administrator, whom the server guard exempts, keeps every state as a repair path', () => {
		expect(offeredFor('Pending', 'Administrator')).toEqual(expect.arrayContaining(['Approved', 'Executed']));
	});
});
