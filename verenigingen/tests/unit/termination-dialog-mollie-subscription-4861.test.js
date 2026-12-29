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
const REQUEST_FIELDS = JSON.parse(
	fs.readFileSync(
		path.join(
			__dirname,
			'../../verenigingen/doctype/membership_termination_request/membership_termination_request.json'
		),
		'utf8'
	)
).fields.map((f) => f.fieldname);

function openDialog4861(impact) {
	let options = null;
	let confirmation = null;
	const inserted = [];
	const ctx = {
		window: {},
		frappe: {
			ui: {
				Dialog: class {
					constructor(opts) {
						options = opts;
					}
					show() {}
					hide() {}
				}
			},
			datetime: { get_today: () => '2026-12-24', add_days: (date) => date, str_to_user: (date) => date },
			set_route() {},
			show_alert() {},
			confirm(message, yes) {
				confirmation = message;
				yes();
			},
			call(opts) {
				if (opts.method === 'frappe.client.insert') {
					inserted.push(opts.args.doc);
					opts.callback({ message: { name: 'TERM-1' } });
				} else {
					opts.callback({ message: impact });
				}
			}
		},
		__: (text, args) => text.replace(/\{(\d)\}/g, (_match, index) => args[index])
	};
	vm.createContext(ctx);
	vm.runInContext(SRC, ctx);
	ctx.window.TerminationUtils.show_termination_dialog('MEM-1', 'Test Member');
	const field = options.fields.find((f) => f.fieldname === 'cancel_sepa_mandates');
	const submit = (values) => {
		options.primary_action(values);
		return { doc: inserted.pop(), confirmation };
	};
	return { field, submit, options, html: options.fields.map((f) => f.options || '').join('') };
}

describe('termination dialog and the Mollie subscription (#4861)', () => {
	test('a running subscription: cancelled whatever is ticked, mandate not revoked', () => {
		const { field, html } = openDialog4861({ sepa_mandates: 0, mollie_mandates: 1, mollie_subscriptions: 1 });
		expect(field.label).toBe('Cancel SEPA Mandates');
		expect(field.default).toBe(1);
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

	test('the box about SEPA mandates is sent under the name of the field on the request', () => {
		const { submit } = openDialog4861({ sepa_mandates: 1 });
		expect(REQUEST_FIELDS).toContain('cancel_sepa_mandates');
		expect(submit({ cancel_sepa_mandates: 1 }).doc.cancel_sepa_mandates).toBe(1);
		expect(submit({ cancel_sepa_mandates: 0 }).doc.cancel_sepa_mandates).toBe(0);
		// left out would become 1: that is the default of the field
		expect(submit({}).doc.cancel_sepa_mandates).toBe(0);
	});

	test('the confirmation names the Mollie subscription, whatever is ticked', () => {
		const text = 'Cancel the Mollie subscription for the dues (always)';
		expect(openDialog4861({ mollie_subscriptions: 1 }).submit({}).confirmation).toContain(text);
		expect(openDialog4861({ mollie_subscriptions: 0 }).submit({}).confirmation).not.toContain(text);
	});

	test('the box about memberships does not claim the Mollie subscription', () => {
		const { options, submit } = openDialog4861({ mollie_subscriptions: 1 });
		const box = options.fields.find((f) => f.fieldname === 'cancel_memberships_and_subscriptions');
		expect(`${box.label} ${box.description}`).not.toMatch(/subscription/i);
		const { confirmation } = submit({ cancel_memberships_and_subscriptions: 1 });
		expect(confirmation).toContain('Cancel memberships and dues schedules');
	});

	test('SEPA only: as before', () => {
		const { field } = openDialog4861({ sepa_mandates: 2, mollie_mandates: 0, mollie_subscriptions: 0 });
		expect(field.default).toBe(1);
		expect(field.description).toBe('Will cancel 2 SEPA mandate(s)');
	});
});

describe('termination dialog and the open dues invoices (#5046)', () => {
	const box = (impact) =>
		openDialog4861(impact).options.fields.find((f) => f.fieldname === 'cancel_outstanding_invoices');

	test('the box is off, also when there are open dues invoices', () => {
		expect(box({ outstanding_invoices: 3, cancellable_invoices: 2 }).default).toBe(0);
		expect(box({ outstanding_invoices: 0, cancellable_invoices: 0 }).default).toBe(0);
	});

	test('the text says what happens with and without a tick, and promises no cancelling by itself', () => {
		const text = box({ outstanding_invoices: 3, cancellable_invoices: 2 }).description;
		expect(text).toContain('Not ticked: open dues invoices stay open');
		expect(text).toContain('Ticked: 2 open dues invoice(s) are cancelled');
		expect(text).toContain('1 other outstanding invoice(s)');
		expect(text).toContain('A termination request always cancels open dues invoices for periods that start after the termination date');
		expect(text).not.toMatch(/will cancel/i);
	});

	test('the request gets what the box says, and the confirmation names cancelling only when ticked', () => {
		const { submit } = openDialog4861({ outstanding_invoices: 1, cancellable_invoices: 1 });
		const untouched = submit({ cancel_outstanding_invoices: 0 });
		expect(untouched.doc.cancel_outstanding_invoices).toBe(0);
		expect(untouched.confirmation).not.toContain('Cancel outstanding invoices');
		const ticked = submit({ cancel_outstanding_invoices: 1 });
		expect(ticked.doc.cancel_outstanding_invoices).toBe(1);
		expect(ticked.confirmation).toContain('Cancel outstanding invoices');
	});

	test('without a tick, the confirmation names the invoices for periods after the chosen date', () => {
		const { submit } = openDialog4861({
			cancellable_invoices: 3,
			cancellable_invoice_starts: ['2026-12-01', '2027-01-01', '2027-02-01']
		});
		const line = (n) => `Cancel ${n} open dues invoice(s) for periods that start after the termination date`;
		const text = (termination_date, ticked = 0) =>
			submit({ termination_date, cancel_outstanding_invoices: ticked }).confirmation;
		expect(text('2026-12-15')).toContain(line(2));
		expect(text('2027-01-01')).toContain(line(1)); // a period that starts on the day itself is not after it
		expect(text('2027-02-01')).not.toContain('after the termination date');
		expect(text('2026-12-15', 1)).not.toContain('after the termination date'); // all of them go
		const none = openDialog4861({}).submit({ termination_date: '2026-12-15' });
		expect(none.confirmation).not.toContain('after the termination date');
	});
});
