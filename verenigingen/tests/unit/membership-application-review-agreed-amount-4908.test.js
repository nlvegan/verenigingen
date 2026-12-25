/**
 * @fileoverview The approve dialog's optional amount (#4908), and the reason of a refused approval.
 * The real page class runs in a vm context; only the framework edge (frappe.call, Dialog, msgprint) is
 * stubbed. A refused frappe.call rejects with the HTTP response, which has no `message`.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const PAGE = path.join(
	__dirname,
	'../../verenigingen/page/membership_application_review/membership_application_review.js'
);

function loadPage(approve) {
	const state = { dialog: null, sent: [], shown: [], pending: null };
	const sandbox = {
		frappe: {
			pages: { 'membership-application-review': { render_application_changes: () => '' } },
			route_options: null,
			call: async ({ method, args }) => {
				if (!method.endsWith('.approve_application')) {
					return { message: [] };
				}
				state.sent.push(args);
				return approve(args);
			},
			confirm: (_msg, yes) => {
				state.pending = yes();
			},
			msgprint: (opts) => state.shown.push(opts.message || opts),
			show_alert() {},
			ui: {
				Dialog: class {
					constructor(opts) {
						Object.assign(this, opts);
						state.dialog = this;
					}
					show() {}
					hide() {}
				}
			},
			utils: { escape_html: (s) => String(s).replace(/</g, '&lt;') }
		},
		verenigingen: { utils: { getHttpErrorMessage: (body, fallback) => (body && body.reason) || fallback } },
		__: (s) => s,
		console: { error() {} },
		window: { location: { search: '' } },
		document: { addEventListener() {} },
		URL,
		URLSearchParams,
		$: () => ({ html() {}, val: () => '', on() {} })
	};
	vm.createContext(sandbox);
	vm.runInContext(`${fs.readFileSync(PAGE, 'utf8')}\n;this.__Cls = MembershipApplicationReview;`, sandbox);
	const page = new sandbox.__Cls({});
	page.applications = [
		{ name: 'APP-A', membership_type: 'T', applicant_name: 'A' },
		{ name: 'APP-B', membership_type: 'T', applicant_name: 'B' }
	];
	page.selected_application_names = () => ['APP-A', 'APP-B'];
	page.duplicate_warning_field = async () => ({ fields: [] });
	page.load_applications = () => {};
	page.load_statistics = () => {};
	return { page, state };
}

const approved = () => ({ message: { success: true } });
const refusal = () => Promise.reject({ responseJSON: { reason: 'A chose 20.00 (Monthly) for <T>' } });

describe('the amount in the approve dialog', () => {
	test('the field is optional and says when it is needed', async () => {
		const { page, state } = loadPage(approved);
		await page.approve_application('APP-A');
		const field = state.dialog.fields.find((f) => f.fieldname === 'agreed_amount');
		expect(field.fieldtype).toBe('Currency');
		expect(field.reqd).toBeFalsy();
		expect(field.default).toBeUndefined();
		expect(field.description).toContain('only if the applicant chose an amount');
	});

	test('0 is sent as 0 and an empty field as null', async () => {
		const { page, state } = loadPage(approved);
		await page.approve_application('APP-A');
		await state.dialog.primary_action({ membership_type: 'T', agreed_amount: 0 });
		await state.dialog.primary_action({ membership_type: 'T' });
		await state.dialog.primary_action({ membership_type: 'T', agreed_amount: 12.5 });
		expect(state.sent.map((args) => args.agreed_amount)).toEqual([0, null, 12.5]);
	});

	test('another membership type clears the amount, the same one does not', async () => {
		const { page, state } = loadPage(approved);
		await page.approve_application('APP-A');
		const values = { membership_type: 'T', agreed_amount: 150 };
		state.dialog.get_value = (name) => values[name];
		state.dialog.set_value = (name, value) => {
			values[name] = value;
		};
		const { onchange } = state.dialog.fields.find((f) => f.fieldname === 'membership_type');
		onchange();
		expect(values.agreed_amount).toBe(150);
		values.membership_type = 'U';
		onchange();
		expect(values.agreed_amount).toBeNull();
	});

	test('a refused approval shows the reason of the server', async () => {
		const { page, state } = loadPage(refusal);
		await page.approve_application('APP-A');
		await state.dialog.primary_action({ membership_type: 'T' });
		expect(state.shown[0]).toContain('A chose 20.00 (Monthly) for &lt;T>');
	});
});

test('bulk approval names the stopped application with the reason and goes on', async () => {
	const { page, state } = loadPage((args) => (args.application_name === 'APP-A' ? refusal() : approved()));
	page.bulk_approve();
	await state.pending;
	expect(state.sent.map((args) => args.application_name)).toEqual(['APP-A', 'APP-B']);
	expect(state.shown[0]).toContain('Approved: 1');
	expect(state.shown[0]).toContain('APP-A: A chose 20.00 (Monthly)');
	expect(state.sent[0]).not.toHaveProperty('agreed_amount');
});
