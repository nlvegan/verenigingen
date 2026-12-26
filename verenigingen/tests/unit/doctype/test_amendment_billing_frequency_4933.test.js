/* eslint-env jest */
/**
 * The amendment form asks how often an amount is billed before it saves, if the new type is normally billed
 * at another frequency than the member has (#4933). Drives the real form script.
 */

const { setupTestMocks, createMockForm } = require('../../setup/frappe-mocks');
const { loadFrappeController } = require('../../setup/controller-loader');

setupTestMocks();

const ASK = {
	amount: '€ 120.00',
	billed: '€ 120.00 per month',
	type: 'Yearly <b>',
	present: 'per month',
	usual: 'per year',
	ask: true,
	options: [
		{ value: 'Monthly', label: 'per month' },
		{ value: 'Annual', label: 'per year' }
	]
};

describe('amendment form: how often is the amount billed', () => {
	let handlers;
	let dialogs;
	let frm;

	beforeEach(() => {
		dialogs = [];
		global.__ = (text, args) => text.replace(/\{(\d)\}/g, (_match, i) => args[i]);
		global.frappe.validated = true;
		global.frappe.utils = {
			...global.frappe.utils,
			escape_html: (text) => text.replace(/</g, '&lt;').replace(/>/g, '&gt;')
		};
		global.frappe.user = { has_role: () => true };
		global.frappe.prompt = jest.fn();
		global.frappe.ui.Dialog = class {
			constructor(options) {
				this.options = options;
				dialogs.push(this);
			}

			show() {}

			hide() {
				this.onhide();
			}
		};
		handlers = loadFrappeController(
			require.resolve('../../../verenigingen/doctype/contribution_amendment_request/contribution_amendment_request.js')
		)['Contribution Amendment Request'];
		frm = createMockForm({
			doc: { membership: 'MEMB-1', amendment_type: 'Membership Type Change', status: 'Pending Approval' }
		});
		frm.is_new = () => false;
		frm.set_value = jest.fn(() => Promise.resolve());
		frm.set_intro = jest.fn();
		frm.set_df_property = jest.fn();
		frm.toggle_display = jest.fn();
		frm.buttons = {};
		frm.add_custom_button = (label, action) => {
			frm.buttons[label] = action;
			return { addClass: () => {} };
		};
	});

	const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

	async function save(billing, answer) {
		global.frappe.call = jest.fn(() => Promise.resolve({ message: billing }));
		const saving = handlers.before_save(frm);
		expect(typeof saving.then).toBe('function'); // the form waits for it
		await flush();
		if (dialogs.length) {
			answer(dialogs[0]);
		}
		await saving;
	}

	it('names the amount and both frequencies, and fills in the answer', async () => {
		await save(ASK, (dialog) => dialog.options.primary_action.call(dialog, { frequency: 'Annual' }));
		const [question, select] = dialogs[0].options.fields;
		expect(question.options).toContain('Yearly &lt;b&gt; is normally billed per year');
		expect(question.options).toContain('billed per month now');
		expect(select.options.map((option) => option.label)).toEqual(['', '€ 120.00 per month', '€ 120.00 per year']);
		expect(select.reqd).toBe(1);
		expect(frm.set_value).toHaveBeenCalledWith('replacement_billing_frequency', 'Annual');
		expect(global.frappe.validated).toBe(true);
	});

	it('does not save if the question is closed', async () => {
		await save(ASK, (dialog) => dialog.hide());
		expect(global.frappe.validated).toBe(false);
		expect(frm.set_value).not.toHaveBeenCalled();
	});

	it('leaves the field empty for a custom frequency that is kept', async () => {
		await save(ASK, (dialog) => dialog.options.primary_action.call(dialog, { frequency: 'Custom' }));
		expect(frm.set_value).toHaveBeenCalledWith('replacement_billing_frequency', '');
		expect(global.frappe.validated).toBe(true);
	});

	it('asks nothing if there is nothing to choose, or if it is decided already', async () => {
		await save({ ...ASK, ask: false });
		await save(null);
		frm.doc.status = 'Approved';
		await save(ASK);
		expect(dialogs).toHaveLength(0);
		expect(global.frappe.validated).toBe(true);
	});

	it('shows the approver what will be billed, in the form and in the question to approve', () => {
		frm.doc.__onload = { billing: ASK };
		handlers.refresh(frm);
		expect(frm.set_df_property).toHaveBeenCalledWith(
			'requested_amount',
			'description',
			'Will be billed: € 120.00 per month'
		);
		expect(frm.set_intro).toHaveBeenLastCalledWith(expect.stringContaining('€ 120.00 per month'), 'orange');
		frm.buttons.Approve();
		const [first] = global.frappe.prompt.mock.calls[0][0];
		expect(first.options).toContain('Will be billed: € 120.00 per month');
		expect(first.options).toContain('normally billed per year');
	});

	it('tells the approver that another frequency than the usual one was chosen', () => {
		const chosen = { ...ASK, ask: false, unusual: true, usual: 'per month', billed: '€ 120.00 per year' };
		const text = 'Yearly &lt;b&gt; is normally billed per month. Will be billed: € 120.00 per year';
		frm.doc.__onload = { billing: chosen };
		handlers.refresh(frm);
		expect(frm.set_intro).toHaveBeenLastCalledWith(text, 'orange');
		frm.buttons.Approve();
		expect(global.frappe.prompt.mock.calls[0][0][0].options).toBe(`<p>${text}</p>`);
		frm.set_intro.mockClear();
		frm.doc.__onload = { billing: { ...chosen, unusual: false } };
		handlers.refresh(frm);
		expect(frm.set_intro.mock.calls).toEqual([['']]);
	});

	it('ignores an older answer that comes in later', async () => {
		const answers = [];
		global.frappe.call = jest.fn(() => new Promise((resolve) => answers.push(resolve)));
		handlers.requested_membership_type(frm);
		handlers.replacement_billing_frequency(frm);
		answers[1]({ message: { ...ASK, ask: false, billed: 'new' } });
		await flush();
		answers[0]({ message: ASK });
		await flush();
		expect(frm.billing.billed).toBe('new');
	});
});
