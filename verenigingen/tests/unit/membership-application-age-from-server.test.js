/**
 * @fileoverview #3908: the application form renders the SERVER's age verdict; it carries
 * no minimum-age constants of its own (limits live in Verenigingen Settings).
 */
require('../../public/js/membership_application.js');

const proto = window.MembershipApplication.prototype;
const METHOD = 'verenigingen.api.membership_application.validate_birth_date';

function setup(answer) {
	const warning = { text: jest.fn().mockReturnThis(), show: jest.fn(), hide: jest.fn() };
	global.$ = jest.fn((sel) => (sel === '#age-warning' ? warning : { val: () => '2015-01-01' }));
	global.frappe = { call: jest.fn((opts) => opts.callback({ message: answer })) };
	proto.calculateAndShowAge.call({});
	return warning;
}

test('asks the server and shows its refusal message verbatim', () => {
	const w = setup({ success: false, error: { message: 'Member must be at least 21 years old' } });
	expect(global.frappe.call.mock.calls[0][0].method).toBe(METHOD);
	expect(w.text).toHaveBeenCalledWith('Member must be at least 21 years old');
});

test('shows the server warning on a valid answer', () => {
	const w = setup({ success: true, data: { valid: true, warning: 'consent needed' } });
	expect(w.text).toHaveBeenCalledWith('consent needed');
});

test('control: a clean valid answer hides the warning', () => {
	const w = setup({ success: true, data: { valid: true } });
	expect(w.hide).toHaveBeenCalled();
	expect(w.show).not.toHaveBeenCalled();
});
