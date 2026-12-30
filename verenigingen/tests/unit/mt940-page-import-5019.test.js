/* eslint-env jest */
/* eslint-disable no-new-func -- the page script is plain browser JS inside a Jinja template; evaluating it is the only way to drive the real code. */
/**
 * @fileoverview /mt940_import sends a file to the import of the form and shows what it answers (#5019):
 * created, skipped, errors, and every line that staff should look at.
 *
 * The REAL script of the page runs in jsdom with a stubbed frappe.call. The answers have the shape that
 * tests/payment/test_mt940_page_import_5019.py asserts on the real endpoint.
 */
const fs = require('fs');
const path = require('path');

const TEMPLATE = path.join(__dirname, '../../templates/pages/mt940_import.html');

function submitImport(answer) {
	document.body.innerHTML = '';
	const elements = {};
	const byId = (id) => {
		if (!elements[id]) elements[id] = document.body.appendChild(document.createElement('div'));
		return elements[id];
	};
	let ready;
	const page = {
		getElementById: byId,
		createElement: (tag) => document.createElement(tag),
		addEventListener: (_event, listener) => (ready = listener)
	};
	const calls = [];
	const frappe = {
		msgprint() {},
		call(options) {
			calls.push(options);
			options.callback({ message: answer });
		}
	};
	const script = [...fs.readFileSync(TEMPLATE, 'utf8').matchAll(/<script\b[^>]*>([\s\S]*?)<\/script\b[^>]*>/gi)]
		.map((match) => match[1])
		.find((block) => block.includes("addEventListener('DOMContentLoaded'"))
		.replace(/\{\{[^}]*\}\}/g, "''");
	function FileReader() {
		this.readAsBinaryString = () => this.onload({ target: { result: ':20:X' } });
	}
	new Function('frappe', 'document', 'FileReader', 'btoa', script)(frappe, page, FileReader, (text) => `b64 ${text}`);
	ready();
	byId('bank_account').value = 'Bank - TC';
	Object.defineProperty(byId('mt940_file'), 'files', { value: [{ name: 'x.sta' }] });
	byId('mt940-import-form').dispatchEvent(new window.Event('submit', { cancelable: true }));
	return { calls, alert: byId('results-alert').className, results: byId('results-content') };
}

const done = (overrides) => ({
	success: true,
	message: 'Import completed: 2 transactions created, 1 skipped',
	bank_account: 'Bank - TC',
	transactions_created: 2,
	transactions_skipped: 1,
	errors: [],
	lines_to_check: [],
	repeated_lines: [],
	...overrides
});

describe('/mt940_import file import (#5019)', () => {
	test('sends the file and the account to the import of the form', () => {
		const { calls } = submitImport(done());
		expect(calls).toHaveLength(1);
		expect(calls[0].method).toBe(
			'verenigingen.verenigingen_payments.utils.mt940_import.import_mt940_page_file'
		);
		expect(calls[0].args).toEqual({ bank_account: 'Bank - TC', file_content: 'b64 :20:X' });
	});

	test('shows account, created and skipped, and no empty lists', () => {
		const { alert, results } = submitImport(done());
		expect(alert).toBe('alert alert-success');
		expect(results.textContent).toContain('Bank Account: Bank - TC');
		expect(results.textContent).toContain('Transactions Created: 2');
		expect(results.textContent).toContain('Transactions Skipped: 1');
		expect(results.querySelectorAll('li')).toHaveLength(0);
	});

	test('shows the lines to check and the repeated lines', () => {
		const { alert, results } = submitImport(done({ lines_to_check: ['line A', 'line B'], repeated_lines: ['line C'] }));
		expect(alert).toBe('alert alert-success');
		expect([...results.querySelectorAll('li')].map((item) => item.textContent)).toEqual(['line A', 'line B', 'line C']);
	});

	test('zero created is shown: that is what staff need to see', () => {
		const { results } = submitImport(done({ transactions_created: 0, transactions_skipped: 0 }));
		expect(results.textContent).toContain('Transactions Created: 0');
		expect(results.textContent).toContain('Transactions Skipped: 0');
	});

	test('the page has no debug buttons: what they called does not exist', () => {
		const page = fs.readFileSync(TEMPLATE, 'utf8');
		expect(page).not.toMatch(/member_management_debug|debug-btn|test-extraction-btn/);
		expect(page).toContain('id="import-btn"');
	});

	test('an import with a failed line is not called successful', () => {
		const { alert, results } = submitImport(done({ errors: ['Transaction error: line D'] }));
		expect(alert).toBe('alert alert-warning');
		expect(results.textContent).not.toContain('Successful');
		expect(results.textContent).toContain('Transaction error: line D');
	});

	test('a refused file shows the reason', () => {
		const { alert, results } = submitImport({ success: false, message: 'IBAN mismatch' });
		expect(alert).toBe('alert alert-danger');
		expect(results.textContent).toContain('IBAN mismatch');
	});

	test.each(['errors', 'lines_to_check', 'repeated_lines'])('text from the bank in %s is not markup', (field) => {
		const { results } = submitImport(done({ [field]: ['<img src=x onerror=alert(1)>'] }));
		expect(results.querySelector('img')).toBeNull();
		expect(results.textContent).toContain('<img src=x');
	});
});
