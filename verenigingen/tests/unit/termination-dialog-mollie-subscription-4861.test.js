/**
 * @fileoverview The termination dialog says what happens to a Mollie subscription (#4861).
 *
 * It promised "Will cancel 1 Mollie mandate(s)", which never happened. The shipped file is evaluated in
 * a vm with the framework edge stubbed, and the fields given to frappe.ui.Dialog are read.
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = fs.readFileSync(path.join(__dirname, '../../public/js/member/js_modules/termination-utils.js'), 'utf8');

function openDialog4861(impact) {
	let options = null;
	const ctx = {
		window: {},
		frappe: {
			ui: {
				Dialog: class {
					constructor(opts) {
						options = opts;
					}
					show() {}
				}
			},
			datetime: { get_today: () => '2026-12-24', add_days: (date) => date },
			call: (opts) => opts.callback({ message: impact })
		},
		__: (text, args) => text.replace(/\{(\d)\}/g, (_match, index) => args[index])
	};
	vm.createContext(ctx);
	vm.runInContext(SRC, ctx);
	ctx.window.TerminationUtils.show_termination_dialog('MEM-1', 'Test Member');
	const field = options.fields.find((f) => f.fieldname === 'deactivate_sepa_mandates');
	return { field, html: options.fields.map((f) => f.options || '').join('') };
}

describe('termination dialog and the Mollie subscription (#4861)', () => {
	test('a running subscription: cancelled whatever is ticked, mandate not revoked', () => {
		const { field, html } = openDialog4861({ sepa_mandates: 0, mollie_mandates: 1, mollie_subscriptions: 1 });
		expect(field.label).toBe('Cancel SEPA Mandates');
		expect(field.default).toBe(0);
		expect(field.description).toContain('No SEPA mandates found');
		expect(field.description).toContain('always cancelled, shortly after the termination');
		expect(field.description).toContain('Mollie mandate is not revoked');
		expect(field.description).not.toMatch(/will cancel .*mollie/i);
		expect(html).toContain('Mollie Subscriptions:</strong> 1');
	});

	test('a mandate without a subscription: nothing is promised', () => {
		const { field } = openDialog4861({ sepa_mandates: 0, mollie_mandates: 1, mollie_subscriptions: 0 });
		expect(field.description).toBe('No SEPA mandates found<br>The Mollie mandate is not revoked.');
	});

	test('SEPA only: as before', () => {
		const { field } = openDialog4861({ sepa_mandates: 2, mollie_mandates: 0, mollie_subscriptions: 0 });
		expect(field.default).toBe(1);
		expect(field.description).toBe('Will cancel 2 SEPA mandate(s)');
	});
});
