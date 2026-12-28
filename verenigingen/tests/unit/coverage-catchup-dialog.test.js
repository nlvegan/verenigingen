/**
 * @fileoverview Membership Dues Coverage Analysis: the catch-up dialog.
 *
 * The shipped report script is evaluated in a vm with the framework edge stubbed. The handler runs
 * for real: the dialog lists the members the catch-up refused or held back, and after the run it
 * lists every error the endpoint returned, escaped. This does not replace a click-through.
 */

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = fs.readFileSync(
	path.join(
		__dirname,
		'../../verenigingen/report/membership_dues_coverage_analysis/membership_dues_coverage_analysis.js'
	),
	'utf8'
);

const escape_html = (s) =>
	String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

function load({ callResult } = {}) {
	const seen = { msgprints: [], dialogs: [], calls: [] };
	const sandbox = {
		__: (s) => s,
		frappe: {
			query_reports: {},
			datetime: { add_months: (d) => d, get_today: () => '2026-12-24', month_start: () => '2026-12-01' },
			utils: { escape_html },
			msgprint: (m) => seen.msgprints.push(m),
			call: (opts) => {
				seen.calls.push(opts);
				if (callResult) opts.callback({ message: callResult });
			},
			ui: {
				Dialog: class {
					constructor(config) {
						this.config = config;
						seen.dialogs.push(this);
					}
					show() {}
					hide() {}
				}
			}
		}
	};
	vm.runInNewContext(SRC, sandbox);
	return { seen, sandbox };
}

function report(data) {
	return { data, get_values: () => ({}), refresh: () => {} };
}

const REFUSED = {
	member: 'MEM-1',
	member_name: 'Refused <b>Member</b>',
	catchup_required: 0,
	catchup_attention: 1,
	catchup_periods: 'Catch-up refused: Billing frequency is blank or unknown ()'
};
const BILLABLE = {
	member: 'MEM-2',
	member_name: 'Billable',
	catchup_required: 1,
	catchup_attention: 0,
	catchup_amount: 10,
	catchup_periods: '2026-01-01 to 2026-01-31 (€10)'
};

describe('catch-up dialog', () => {
	test('with nothing to bill, a refused member is still named, escaped', () => {
		const { seen, sandbox } = load();
		sandbox.generate_catchup_invoices(report([REFUSED]));
		const shown = seen.msgprints[0];
		expect(shown).toContain('No members require catch-up invoices.');
		expect(shown).toContain('Refused &lt;b&gt;Member&lt;/b&gt;');
		expect(shown).toContain('Catch-up refused');
		expect(shown).not.toContain('<b>Member</b>');
	});

	test('the confirmation dialog lists refused members next to the billable ones', () => {
		const { seen, sandbox } = load();
		sandbox.generate_catchup_invoices(report([REFUSED, BILLABLE]));
		const html = seen.dialogs[0].config.fields[0].options;
		expect(html).toContain('Needs attention');
		expect(html).toContain('MEM-1');
		expect(html).toContain('Billable (MEM-2)');
	});

	test('after the run every returned error is listed, escaped', () => {
		const result = {
			message: 'Generated 1 catch-up invoices (2 not billed or failed)',
			generated_invoices: [],
			errors: ['Not billed for MEM-3: overlaps invoice <script>x</script>', 'MEM-4: refused']
		};
		const { seen, sandbox } = load({ callResult: result });
		sandbox.generate_catchup_invoices(report([BILLABLE]));
		seen.dialogs[0].config.primary_action({ confirm_generation: 1 });
		const shown = seen.msgprints[0];
		expect(shown.indicator).toBe('orange');
		expect(shown.message).toContain('Generated 1 catch-up invoices');
		expect(shown.message).toContain('MEM-4: refused');
		expect(shown.message).toContain('&lt;script&gt;x&lt;/script&gt;');
		expect(shown.message).not.toContain('<script>');
	});

	test('a clean run stays green and lists nothing', () => {
		const { seen, sandbox } = load({ callResult: { message: 'Generated 1 catch-up invoices', errors: [] } });
		sandbox.generate_catchup_invoices(report([BILLABLE]));
		seen.dialogs[0].config.primary_action({ confirm_generation: 1 });
		expect(seen.msgprints[0].indicator).toBe('green');
		expect(seen.msgprints[0].message).not.toContain('<ul>');
	});
});
