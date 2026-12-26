/**
 * @fileoverview #4859: the "Cancel Mollie Mandate" button on the member form must show why the server
 * did not revoke the mandate, and must not report success then.
 *
 * Drives the REAL add_mollie_mandate_actions from member.js; only the framework edge is stubbed.
 */

const fs = require('fs');
const path = require('path');

const MEMBER_JS = path.join(__dirname, '../../verenigingen/doctype/member/member.js');

function loadMandateActions4859(frappe) {
	const source = fs.readFileSync(MEMBER_JS, 'utf8');
	const start = source.indexOf('function add_mollie_mandate_actions(frm) {');
	const end = source.indexOf('\n}\n', start);
	if (start < 0 || end < 0) throw new Error('add_mollie_mandate_actions not found in member.js');
	const translate = (s, args) => (args ? s.replace(/\{(\d+)\}/g, (_, i) => args[i]) : s);
	// member.js is plain browser JS (no module system), so evaluating it is the only way to drive it.
	// eslint-disable-next-line no-new-func
	const factory = new Function('frappe', '__', `${source.slice(start, end + 2)}\nreturn add_mollie_mandate_actions;`);
	return factory(frappe, translate);
}

/** Press the button, confirm, give a reason; the server answers `message`. */
function pressCancelMandate4859(message) {
	const frm = {
		doc: { full_name: 'Test Member', mollie_customer_id: 'cst_1', mollie_mandate_id: 'mdt_1' },
		buttons: {},
		add_custom_button(label, action) {
			this.buttons[label] = action;
		},
		reload_doc: jest.fn()
	};
	const frappe = {
		user_roles: ['System Manager'],
		confirm: (text, yes) => yes(),
		prompt: (field, submit) => submit({ reason: 'test' }),
		call: jest.fn((opts) => opts.callback({ message })),
		msgprint: jest.fn(),
		utils: { escape_html: (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;') }
	};
	loadMandateActions4859(frappe)(frm);
	frm.buttons['Cancel Mollie Mandate']();
	expect(frappe.call.mock.calls[0][0].method).toMatch(/admin_revoke_mandate$/);
	expect(frappe.msgprint).toHaveBeenCalledTimes(1);
	return { shown: frappe.msgprint.mock.calls[0][0], frm };
}

describe('Cancel Mollie Mandate on the member form (#4859)', () => {
	test('a refusal is shown in red with its text', () => {
		const { shown, frm } = pressCancelMandate4859({
			status: 'error',
			error: 'The mandate was not revoked. Still active: sub_2 (<HTTPSConnection object> timed out)',
			cancelled_subscriptions: ['sub_1'],
			active_subscriptions: ['sub_2']
		});
		expect(shown.indicator).toBe('red');
		expect(shown.message).toContain('Still active: sub_2');
		// Unescaped, the browser would read this part of the error as a tag and hide it
		expect(shown.message).toContain('&lt;HTTPSConnection object&gt; timed out');
		expect(frm.reload_doc).not.toHaveBeenCalled();
	});

	test('a success is shown in green with the number of cancelled subscriptions', () => {
		const { shown, frm } = pressCancelMandate4859({
			status: 'success',
			cancelled_subscriptions: ['sub_1', 'sub_2']
		});
		expect(shown.indicator).toBe('green');
		expect(shown.message).toContain('2 subscription(s)');
		expect(frm.reload_doc).toHaveBeenCalled();
	});
});
