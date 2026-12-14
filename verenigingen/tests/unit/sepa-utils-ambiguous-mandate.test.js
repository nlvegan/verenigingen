// #2405: the member-form indicator must show an explicit warning when the server
// reports several Active mandates, and must not offer "Create SEPA Mandate".
const fs = require('fs');
const path = require('path');

const source = fs.readFileSync(path.join(__dirname, '../../public/js/member/js_modules/sepa-utils.js'), 'utf8');

function runCheck(serverMessage, frmOverrides = {}) {
	global.window = global;
	global.__ = (text, args) => (args ? text.replace(/\{(\d+)\}/g, (_m, i) => args[i]) : text);
	global.unwrapOperationResult = (msg) => msg;
	global.frappe = {
		call: jest.fn((opts) => opts.callback({ message: serverMessage })),
		set_route: jest.fn(),
		utils: { escape_html: (t) => String(t).replace(/</g, '&lt;').replace(/>/g, '&gt;') }
	};
	// eslint-disable-next-line no-eval
	(0, eval)(source);

	const frm = {
		doc: { name: 'MEM-1', iban: 'NL91ABNA0417164300', payment_method: 'SEPA Direct Debit' },
		dashboard: { add_indicator: jest.fn() },
		add_custom_button: jest.fn(),
		...frmOverrides
	};
	jest.useFakeTimers();
	global.window.SepaUtils.check_sepa_mandate_status(frm);
	jest.runAllTimers();
	jest.useRealTimers();
	return frm;
}

const labels = (frm) => frm.add_custom_button.mock.calls.map((c) => c[0]);
const indicators = (frm) => frm.dashboard.add_indicator.mock.calls.map((c) => c[0]);

describe('check_sepa_mandate_status', () => {
	it('shows a warning and view buttons, never Create, when mandates are ambiguous', () => {
		const frm = runCheck({ mandate_ambiguous: true, mandates: ['SM-1', 'SM-2'] });

		expect(indicators(frm)).toEqual(['Multiple active SEPA mandates']);
		expect(labels(frm)).toEqual(['View SEPA Mandate SM-1', 'View SEPA Mandate SM-2']);
		expect(labels(frm)).not.toContain('Create SEPA Mandate');
	});

	it('still shows the single mandate indicator (control)', () => {
		const frm = runCheck({ name: 'SM-1', mandate_id: 'M-1', status: 'Active' });

		expect(indicators(frm)).toEqual(['SEPA Mandate: M-1']);
		expect(labels(frm)).toEqual(['View SEPA Mandate']);
	});

	it('still offers Create when there is no mandate (control)', () => {
		const frm = runCheck(null);

		expect(indicators(frm)).toEqual(['No SEPA Mandate']);
		expect(labels(frm)).toEqual(['Create SEPA Mandate']);
	});

	it('escapes mandate names in ambiguous button labels', () => {
		const frm = runCheck({ mandate_ambiguous: true, mandates: ['<img onerror=x>'] });

		expect(labels(frm)).toEqual(['View SEPA Mandate &lt;img onerror=x&gt;']);
	});

	it('escapes the mandate id in the single mandate indicator', () => {
		const frm = runCheck({ name: 'SM-1', mandate_id: '<img onerror=x>', status: 'Active' });

		expect(indicators(frm)).toEqual(['SEPA Mandate: &lt;img onerror=x&gt;']);
	});
});
