/**
 * @fileoverview Donor form (#5081): the treasurer marks an unpaid donation of this donor as paid.
 *
 * The shipped controller is evaluated in a vm; stubbed are the framework calls the button uses.
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = fs.readFileSync(path.join(__dirname, '../../verenigingen/doctype/donor/donor.js'), 'utf8');
const BUTTON = 'Mark Donation as Paid';

function openForm(history, roles) {
	const seen = { buttons: {}, calls: [], reloads: 0 };
	const ctx = {
		window: {},
		frappe: {
			ui: { form: { on() {} } },
			user: { has_role: (role) => roles.includes(role) },
			utils: { escape_html: (t) => String(t).replace(/</g, '&lt;') },
			datetime: { str_to_user: (d) => d },
			prompt: (fields, primary) => Object.assign(seen, { fields, primary }),
			call: (args) => seen.calls.push(args),
			show_alert() {}
		},
		format_currency: (n) => `€ ${n}`,
		__: (t) => t,
		console
	};
	vm.createContext(ctx);
	vm.runInContext(SRC, ctx);
	ctx.setup_donation_history({
		doc: { name: 'DONOR-1', donor_history: history },
		add_custom_button: (label, action) => {
			seen.buttons[label] = action;
		},
		reload_doc: () => {
			seen.reloads += 1;
		}
	});
	seen.calls = []; // the donation summary
	return seen;
}

const OPEN = {
	donation_reference: 'DNT-1',
	donation_date: '2026-12-01',
	donation_amount: 25,
	payment_method: '<b>Bank',
	paid: 0
};
const PAID = { ...OPEN, donation_reference: 'DNT-2', paid: 1 };

describe('Mark Donation as Paid (#5081)', () => {
	test('the treasurer picks an unpaid donation and the server is called once with it', () => {
		const form = openForm([OPEN, PAID], ['Verenigingen Treasurer']);
		form.buttons[BUTTON]();
		const options = form.fields[0].options;
		expect(options.map((o) => o.value)).toEqual(['DNT-1']);
		expect(options[0].label).toBe('2026-12-01 - € 25 - &lt;b>Bank - DNT-1');

		form.primary({ donation: 'DNT-1' });
		expect(form.calls).toHaveLength(1);
		expect(form.calls[0].method).toBe(
			'verenigingen.verenigingen.doctype.donation.donation.mark_donation_paid_as_treasurer'
		);
		expect(form.calls[0].args).toEqual({ donation_id: 'DNT-1' });
		expect(form.calls[0].freeze).toBe(true);

		form.calls[0].callback({ message: { donation: 'DNT-1' } });
		expect(form.reloads).toBe(1);
	});

	test('no button for somebody else, or when everything is paid', () => {
		expect(openForm([OPEN], ['Verenigingen Administrator', 'Verenigingen Staff']).buttons[BUTTON]).toBeUndefined();
		expect(openForm([PAID], ['Verenigingen Treasurer']).buttons[BUTTON]).toBeUndefined();
		expect(openForm(undefined, ['Verenigingen Treasurer']).buttons[BUTTON]).toBeUndefined();
	});
});
