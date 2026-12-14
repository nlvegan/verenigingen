/**
 * @fileoverview /word-lid asks for the access code on a door that renders the field (#3452). The server is
 * the authority; this only saves the applicant a round trip.
 */

global.frappe = { ready: jest.fn() };
global.__ = (s) => s;

require('../../public/js/short_application.js');

const { problems } = window.ShortApplication;

const MESSAGE = 'Please enter your access code.';

function codeProblems(renderField, code) {
	document.body.innerHTML = `<form id="f">${renderField ? '<input name="access_code">' : ''}</form>`;
	const form = document.getElementById('f');
	const data = {
		first_name: 'A',
		last_name: 'B',
		email: 'a@example.org',
		postal_code: '1234AB',
		house_number: '1',
		address_line1: 'Straat',
		city: 'Utrecht',
		housemate_of_name: 'C',
		housemate_confirmed: 1,
		join_reasons: [],
		access_code: code
	};
	return problems({ form, isRegular: false }, data);
}

describe('short application access code', () => {
	test('a door that renders the field needs a code', () => {
		expect(codeProblems(true, '')).toContain(MESSAGE);
	});

	test('controls: a filled field, and a door without the field, raise no code problem', () => {
		expect(codeProblems(true, 'abc')).not.toContain(MESSAGE);
		expect(codeProblems(false, '')).not.toContain(MESSAGE);
	});
});
