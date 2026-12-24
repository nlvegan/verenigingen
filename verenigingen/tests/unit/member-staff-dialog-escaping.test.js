/**
 * @fileoverview Text stored on a Member must be shown as text, not as markup, in the staff
 * member-merge dialog (member_list.js) and in the fee dialogs of the Member form (member.js).
 *
 * The REAL shipped scripts are evaluated in a vm context with the framework edge stubbed
 * (frappe.ui.Dialog records the HTML field it is given; frappe.call hands back a recorded
 * server value; frappe.utils.escape_html is a verbatim copy of Frappe's). The recorded HTML
 * is set through a real jQuery .html(), as Frappe's HTML control does, and the resulting
 * DOM is inspected: the property is "no element came out of the text" and "the text reads
 * back as the value that was typed".
 *
 * Values reach these dialogs in two shapes: raw (application and desk writes) and already
 * entity-encoded (self-service writes pass through html.escape). Both must read as the
 * typed text, so neither may be escaped a second time.
 */

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const MEMBER_DIR = path.join(__dirname, '../../verenigingen/doctype/member');
const MEMBER_LIST_SRC = fs.readFileSync(path.join(MEMBER_DIR, 'member_list.js'), 'utf8');
const MEMBER_SRC = fs.readFileSync(path.join(MEMBER_DIR, 'member.js'), 'utf8');

// Minimal stand-in for the jQuery calls the scripts make at load time; the dialogs under test
// only need a wrapper element whose .html() sets innerHTML, which is what Frappe's HTML control does.
const wrapperStub = () => {
	const el = document.createElement('div');
	return {
		el,
		html: (h) => {
			el.innerHTML = h;
			return el;
		}
	};
};
const $ = () => wrapperStub();

const ESCAPE_MAP = {
	'&': '&amp;',
	'<': '&lt;',
	'>': '&gt;',
	'"': '&quot;',
	"'": '&#39;',
	'`': '&#x60;',
	'=': '&#x3D;'
};
const escape_html = (txt) => (txt == null ? '' : String(txt).replace(/[&<>"'`=]/g, (c) => ESCAPE_MAP[c] || c));

const MARKUP = '<b id="typed-markup">bold</b>';
const IMG = '<img id="typed-img" src=x onerror=alert(1)>';

function context(extra = {}) {
	const dialogs = [];
	const ctx = {
		console,
		window,
		$,
		jQuery: $,
		setTimeout: () => 0,
		__: (s, a) => (a ? s.replace(/\{(\d+)\}/g, (_, i) => a[i]) : s),
		format_currency: (x) => String(x),
		get_fee_source_label: (s) => s,
		getErrorMessage: () => '',
		cur_frm: null,
		cur_list: null,
		frappe: {
			listview_settings: {},
			boot: {},
			session: {},
			model: {},
			user: { has_role: () => false },
			ui: {
				form: { on() {} },
				Dialog: class {
					constructor(opts) {
						dialogs.push(opts);
						this.show = () => {};
						this.hide = () => {};
						this.$wrapper = $();
					}
				}
			},
			datetime: { str_to_user: (x) => x },
			utils: { escape_html },
			format: (v) => String(v),
			call() {},
			confirm() {},
			show_alert() {},
			msgprint() {},
			require() {},
			provide() {}
		},
		...extra
	};
	vm.createContext(ctx);
	return { ctx, dialogs };
}

function dom(html) {
	const wrap = document.createElement('div');
	wrap.innerHTML = html;
	return wrap;
}

// ---------------------------------------------------------------- member merge dialog

function mergeDialog({ fields = [], warnings = [], source = {}, target = {} }) {
	const { ctx, dialogs } = context();
	vm.runInContext(MEMBER_LIST_SRC, ctx);
	vm.runInContext('globalThis.__render = render_merge_dialog', ctx);
	ctx.__render(
		{
			source: { name: 'S-1', full_name: 'Source Person', email: 'source@example.org', ...source },
			target: { name: 'T-1', full_name: 'Target Person', email: 'target@example.org', ...target },
			fields,
			warnings
		},
		{}
	);
	return dom(dialogs[0].fields[0].options);
}

const mergeField = (over) => ({
	fieldname: 'bank_account_name',
	label: 'Account Holder Name',
	source_value: 'Plain source',
	target_value: 'Plain target',
	has_conflict: true,
	suggested: 'target',
	...over
});

describe('member merge dialog shows member text as text', () => {
	test.each([
		['source_value', 'source'],
		['target_value', 'target']
	])('markup in %s is text, not elements (both sides are escaped, not just one)', (key) => {
		const root = mergeDialog({ fields: [mergeField({ [key]: MARKUP + IMG })] });
		expect(root.querySelectorAll('#typed-markup').length).toBe(0);
		expect(root.querySelectorAll('#typed-img').length).toBe(0);
		expect(root.querySelectorAll('b, img').length).toBe(0);
		expect(root.textContent).toContain(MARKUP + IMG);
	});

	test('markup in both values at once is text on both sides', () => {
		const root = mergeDialog({
			fields: [mergeField({ source_value: '<i id="a">x</i>', target_value: '<u id="b">y</u>' })]
		});
		expect(root.querySelectorAll('#a, #b, i, u').length).toBe(0);
		expect(root.textContent).toContain('<i id="a">x</i>');
		expect(root.textContent).toContain('<u id="b">y</u>');
	});

	test('markup in a warning is text', () => {
		const root = mergeDialog({ warnings: [`Source has plan ${MARKUP}`] });
		expect(root.querySelectorAll('#typed-markup').length).toBe(0);
		expect(root.querySelector('li').textContent).toBe(`Source has plan ${MARKUP}`);
	});

	test('markup in the source and target heading text is text', () => {
		const root = mergeDialog({
			source: { full_name: MARKUP, email: IMG },
			target: { full_name: IMG, email: MARKUP }
		});
		expect(root.querySelectorAll('b, img').length).toBe(0);
		expect(root.textContent).toContain(MARKUP);
		expect(root.textContent).toContain(IMG);
	});

	test('control: apostrophes, ampersands and line breaks read as typed, once-escaped', () => {
		const typed = "O'Brien & Sons\nsecond line <3";
		const root = mergeDialog({ fields: [mergeField({ source_value: typed, target_value: typed })] });
		const labels = root.querySelectorAll('label');
		expect(labels.length).toBe(2);
		labels.forEach((el) => {
			expect(el.textContent).toContain(typed);
			expect(el.textContent).not.toContain('&amp;');
			expect(el.textContent).not.toContain('&#39;');
		});
	});

	test('control: a value stored already entity-encoded reads as the typed text, not double-escaped', () => {
		const root = mergeDialog({
			fields: [mergeField({ source_value: 'O&#x27;Brien &amp; Sons', target_value: 'O&#39;Brien &amp;lt; x' })]
		});
		const labels = root.querySelectorAll('label');
		expect(labels[0].textContent).toContain("O'Brien & Sons");
		// one decode only: a typed "&lt;" survives as the four characters it was
		expect(labels[1].textContent).toContain("O'Brien &lt; x");
	});

	test('control: an encoded markup string is still not an element', () => {
		const root = mergeDialog({ fields: [mergeField({ source_value: escape_html(MARKUP) })] });
		expect(root.querySelectorAll('#typed-markup').length).toBe(0);
		expect(root.textContent).toContain(MARKUP);
	});

	test('control: an empty value still shows the empty marker, and a date still formats', () => {
		const root = mergeDialog({
			fields: [
				mergeField({ source_value: '', target_value: null }),
				mergeField({
					fieldname: 'birth_date',
					label: 'Birth date',
					source_value: '2000-01-02',
					target_value: '2000-01-03'
				})
			]
		});
		expect(root.querySelectorAll('em').length).toBe(2);
		expect(root.textContent).toContain('2000-01-02');
	});
});

// ---------------------------------------------------------------- fee details dialog

function feeDialog(reason) {
	const { ctx, dialogs } = context();
	ctx.frappe.call = (opts) => opts.callback({ message: { amount: 37, source: 'custom_override', reason } });
	vm.runInContext(MEMBER_SRC, ctx);
	vm.runInContext('globalThis.__fee = show_fee_details_dialog', ctx);
	ctx.__fee({ doc: {} });
	return dom(dialogs[0].fields[0].options);
}

describe('fee override reason dialog shows the reason as text', () => {
	test('markup in the reason is text, not elements', () => {
		const root = feeDialog(`Custom amount: ${MARKUP}${IMG}`);
		expect(root.querySelectorAll('#typed-markup, #typed-img, b, img').length).toBe(0);
		expect(root.textContent).toContain(`Custom amount: ${MARKUP}${IMG}`);
	});

	test('control: apostrophes, ampersands and line breaks read as typed', () => {
		const typed = "Member's R&D gift\nsecond line";
		const root = feeDialog(typed);
		expect(root.textContent).toContain(typed);
		expect(root.textContent).not.toContain('&amp;');
	});

	test('control: an already entity-encoded reason reads as typed (no double escape)', () => {
		const root = feeDialog('Member&#x27;s R&amp;D gift');
		expect(root.textContent).toContain("Member's R&D gift");
	});
});

// ---------------------------------------------------------------- amendment status block

function amendmentHtml(reason) {
	const { ctx } = context();
	const wrapper = wrapperStub();
	ctx.frappe.call = (opts) =>
		opts.callback({
			message: [
				{
					name: 'CAR-1',
					amendment_type: 'Fee Change',
					status: 'Pending Approval',
					requested_amount: 12,
					effective_date: '2026-01-01',
					reason
				}
			]
		});
	vm.runInContext(MEMBER_SRC, ctx);
	vm.runInContext('globalThis.__amend = display_amendment_status', ctx);
	const frm = {
		doc: { name: 'M-1' },
		fields_dict: { amendment_status_html: { $wrapper: wrapper } },
		set_df_property() {},
		toggle_display() {},
		get_field: () => null,
		dashboard: { add_indicator() {}, clear_comment() {}, add_comment() {} }
	};
	ctx.__amend(frm);
	return wrapper.el;
}

describe('amendment status block shows the reason as text', () => {
	test('markup in the reason is text, not elements', () => {
		const root = amendmentHtml(MARKUP + IMG);
		expect(root.querySelectorAll('#typed-markup, #typed-img, small b, img').length).toBe(0);
		expect(root.textContent).toContain(MARKUP + IMG);
	});

	test('control: a reason stored already encoded (portal write) reads as typed', () => {
		const root = amendmentHtml('Can&#x27;t afford it &amp; moving');
		expect(root.textContent).toContain("Can't afford it & moving");
	});

	test('control: a raw reason with apostrophe and ampersand reads as typed', () => {
		const root = amendmentHtml("Can't afford it & moving");
		expect(root.textContent).toContain("Can't afford it & moving");
	});
});
