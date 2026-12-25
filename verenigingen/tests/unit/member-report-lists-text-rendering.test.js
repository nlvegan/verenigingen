/**
 * @fileoverview Member-typed text must be shown as text in two staff reports: the expulsion
 * report dialog of the membership termination request list and the high-risk member table of
 * the membership analytics page.
 *
 * The REAL shipped scripts are evaluated in a vm context with the framework edge stubbed and
 * the shared text helper loaded as the desk loads it. The recorded HTML is parsed by jsdom.
 * Values reach these reports raw (desk writes) or already entity-encoded (self-service writes),
 * so both shapes must read as the typed text.
 */

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = path.join(__dirname, '../..');
const HELPERS_SRC = fs.readFileSync(path.join(ROOT, 'public/js/utils/operation-result-helpers.js'), 'utf8');
const LIST_SRC = fs.readFileSync(
	path.join(ROOT, 'verenigingen/doctype/membership_termination_request/membership_termination_request_list.js'),
	'utf8'
);
const ANALYTICS_SRC = fs.readFileSync(
	path.join(ROOT, 'verenigingen/page/membership_analytics/membership_analytics.js'),
	'utf8'
);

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
const TYPED = "O'Brien & Sons\nsecond line Crèdit café";

function context() {
	const dialogs = [];
	const $ = () => ({ on() {}, find() {}, html() {}, val() {} });
	const ctx = {
		console,
		window,
		$,
		jQuery: $,
		__: (s) => s,
		frappe: {
			listview_settings: {},
			pages: {},
			datetime: { str_to_user: (x) => x },
			utils: { escape_html },
			ui: {
				Dialog: class {
					constructor(opts) {
						dialogs.push(opts);
						this.show = () => {};
					}
				}
			},
			provide(namespace) {
				namespace.split('.').reduce((o, key) => (o[key] = o[key] || {}), ctx);
			},
			msgprint() {}
		}
	};
	ctx.frappe.pages['membership-analytics'] = {};
	vm.createContext(ctx);
	vm.runInContext(HELPERS_SRC, ctx);
	return { ctx, dialogs };
}

function dom(html) {
	const wrap = document.createElement('div');
	wrap.innerHTML = html;
	return wrap;
}

function expulsionReport(over) {
	const { ctx, dialogs } = context();
	vm.runInContext(LIST_SRC, ctx);
	vm.runInContext('globalThis.__render = show_expulsion_report_results', ctx);
	ctx.__render([
		{
			member_id: 'M-1',
			member_name: 'Plain Name',
			expulsion_date: '2024-01-01',
			expulsion_type: 'Expulsion',
			chapter_involved: 'Utrecht',
			status: 'Executed',
			initiated_by: 'admin@example.org',
			approved_by: 'board@example.org',
			...over
		}
	]);
	return dom(dialogs[0].fields[0].options);
}

function riskTable(members) {
	const { ctx } = context();
	vm.runInContext(ANALYTICS_SRC, ctx);
	vm.runInContext('globalThis.__build = MembershipAnalytics.prototype.build_risk_members_html', ctx);
	return dom(ctx.__build.call({}, members));
}

const riskMember = (over) => ({
	member_name: 'Plain Name',
	risk_score: 0.5,
	risk_factors: ['Late payments'],
	recommended_action: 'Call the member',
	...over
});

describe('expulsion report shows member text as text', () => {
	test.each(['member_name', 'chapter_involved', 'status', 'initiated_by', 'approved_by', 'expulsion_type'])(
		'markup in %s is text, not elements',
		(key) => {
			const root = expulsionReport({ [key]: MARKUP + IMG });
			expect(root.querySelectorAll('#typed-markup, #typed-img, img').length).toBe(0);
			expect(root.textContent).toContain(MARKUP + IMG);
		}
	);

	test('markup in the member id does not leave the link attribute', () => {
		const root = expulsionReport({ member_id: '"><img id="typed-img" src=x>' });
		expect(root.querySelectorAll('#typed-img, img').length).toBe(0);
		expect(root.querySelector('a').getAttribute('href').startsWith('/app/member/')).toBe(true);
	});

	test('control: apostrophe, ampersand, line break and Dutch characters read as typed, once-escaped', () => {
		const root = expulsionReport({ member_name: TYPED, chapter_involved: TYPED });
		const cells = root.querySelectorAll('td');
		expect(cells[0].textContent).toBe(TYPED);
		expect(cells[3].textContent).toBe(TYPED);
	});

	test.each(['chapter_involved', 'initiated_by', 'approved_by'])(
		'control: %s stored already entity-encoded reads as typed, not double-escaped',
		(field) => {
			const root = expulsionReport({ [field]: 'O&#x27;Brien &amp; Sons' });
			expect(root.textContent).toContain("O'Brien & Sons");
			expect(root.textContent).not.toContain('&amp;');
		}
	);

	test('control: a name stored already entity-encoded reads as typed, not double-escaped', () => {
		const root = expulsionReport({ member_name: 'O&#x27;Brien &amp; Sons' });
		expect(root.querySelector('td').textContent).toBe("O'Brien & Sons");
	});

	test('control: an empty chapter still shows the dash', () => {
		const root = expulsionReport({ chapter_involved: '' });
		expect(root.querySelectorAll('td')[3].textContent).toBe('-');
	});
});

describe('high-risk member table shows member text as text', () => {
	test.each(['member_name', 'recommended_action'])('markup in %s is text, not elements', (key) => {
		const root = riskTable([riskMember({ [key]: MARKUP + IMG })]);
		expect(root.querySelectorAll('#typed-markup, #typed-img, img').length).toBe(0);
		expect(root.textContent).toContain(MARKUP + IMG);
	});

	test('markup in a risk factor is text and the factors stay comma separated', () => {
		const root = riskTable([riskMember({ risk_factors: [MARKUP, IMG, 'Plain'] })]);
		expect(root.querySelectorAll('#typed-markup, #typed-img, img').length).toBe(0);
		expect(root.querySelectorAll('td')[2].textContent).toBe(`${MARKUP}, ${IMG}, Plain`);
	});

	test('control: apostrophe, ampersand, line break and Dutch characters read as typed', () => {
		const root = riskTable([riskMember({ member_name: TYPED })]);
		expect(root.querySelectorAll('td')[0].textContent).toBe(TYPED);
		expect(root.querySelectorAll('td')[1].textContent).toBe('50%');
	});

	test('control: a name stored already entity-encoded reads as typed', () => {
		const root = riskTable([riskMember({ member_name: 'O&#39;Brien &amp; Sons' })]);
		expect(root.querySelectorAll('td')[0].textContent).toBe("O'Brien & Sons");
	});

	test('control: no members still shows the empty message', () => {
		expect(riskTable([]).textContent).toBe('No high-risk members identified');
	});
});
