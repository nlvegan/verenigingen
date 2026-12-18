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

// #4032: a failed call must not leave the previous answer on screen, and change+blur
// (one edit) must cost one request, not two.
function setupWithoutAnswer(value) {
	const warning = { text: jest.fn().mockReturnThis(), show: jest.fn(), hide: jest.fn() };
	global.$ = jest.fn((sel) => (sel === '#age-warning' ? warning : { val: () => value }));
	const calls = [];
	global.frappe = { call: jest.fn((opts) => calls.push(opts)) };
	return { warning, calls };
}

test('an error callback hides a stale warning and allows a retry', () => {
	const { warning, calls } = setupWithoutAnswer('2015-01-01');
	const self = {};
	proto.calculateAndShowAge.call(self);
	expect(typeof calls[0].error).toBe('function');
	calls[0].error();
	expect(warning.hide).toHaveBeenCalled();
	warning.hide.mockClear();
	proto.calculateAndShowAge.call(self);
	expect(calls).toHaveLength(2); // the failed key was released
});

test('change then blur for the same birth date asks the server once', () => {
	const { calls } = setupWithoutAnswer('2015-01-01');
	const self = {};
	proto.calculateAndShowAge.call(self);
	proto.calculateAndShowAge.call(self);
	expect(calls).toHaveLength(1);
});

test('control: a different birth date is asked again', () => {
	let value = '2015-01-01';
	const warning = { text: jest.fn().mockReturnThis(), show: jest.fn(), hide: jest.fn() };
	global.$ = jest.fn((sel) => (sel === '#age-warning' ? warning : { val: () => value }));
	const calls = [];
	global.frappe = { call: jest.fn((opts) => calls.push(opts)) };
	const self = {};
	proto.calculateAndShowAge.call(self);
	value = '2010-05-05';
	proto.calculateAndShowAge.call(self);
	expect(calls).toHaveLength(2);
});

test('entering a date, clearing the field and entering it again asks twice', () => {
	let value = '2015-01-01';
	const warning = { text: jest.fn().mockReturnThis(), show: jest.fn(), hide: jest.fn() };
	global.$ = jest.fn((sel) => (sel === '#age-warning' ? warning : { val: () => value }));
	const calls = [];
	global.frappe = { call: jest.fn((opts) => calls.push(opts)) };
	const self = {};
	proto.calculateAndShowAge.call(self);
	value = '';
	proto.calculateAndShowAge.call(self);
	value = '2015-01-01';
	proto.calculateAndShowAge.call(self);
	expect(calls).toHaveLength(2);
});

test('an error for a replaced date does not hide the warning for the current one', () => {
	let value = '2015-01-01';
	const warning = { text: jest.fn().mockReturnThis(), show: jest.fn(), hide: jest.fn() };
	global.$ = jest.fn((sel) => (sel === '#age-warning' ? warning : { val: () => value }));
	const calls = [];
	global.frappe = { call: jest.fn((opts) => calls.push(opts)) };
	const self = {};
	proto.calculateAndShowAge.call(self);
	value = '2010-05-05';
	proto.calculateAndShowAge.call(self);
	warning.hide.mockClear();
	calls[0].error(); // the older request fails late
	expect(warning.hide).not.toHaveBeenCalled();
});
