/* eslint-disable no-eval -- drives the real inline page script extracted from the template. */
/**
 * @fileoverview dues-coverage-manager.html shows "Generate Invoices for Selected" only to who may create
 * invoices. The counter of the selection sits on that button, so selecting must also work without it.
 */
const fs = require('fs');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, '../../www/dues-coverage-manager.html'), 'utf8');
const script = [...html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script\b[^>]*>/gi)]
	.map((m) => m[1])
	.find((block) => block.includes('function updateSelectedCount'));

function selectAllOn(counter) {
	document.body.innerHTML = `${counter}<input type="checkbox" id="select-all-header">
		<input type="checkbox" class="member-checkbox" data-member="M-1">`;
	window.frappe = { ready: () => {}, call: jest.fn() };
	window.eval(`(function () { ${script}; selectAll(); })()`);
	return document.querySelector('.member-checkbox').checked;
}

describe('dues-coverage-manager selection', () => {
	test('works for a user without the button', () => {
		expect(selectAllOn('')).toBe(true);
	});

	test('control: with the button it counts', () => {
		selectAllOn('<span id="selected-count">0</span>');
		expect(document.getElementById('selected-count').textContent).toBe('1');
	});
});
