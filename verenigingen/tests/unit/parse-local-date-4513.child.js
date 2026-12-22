/**
 * Child process for parse-local-date-sites-4513.test.js (#4513). Not a test file itself.
 *
 * A zone cannot be switched inside a Jest process (process.env is a sandbox copy), so the test
 * runs this script with TZ pinned in the environment: `node <this file> <epoch-ms>`. It loads the
 * REAL page functions (cut out of the templates/scripts, Jinja substituted) and the REAL
 * operation-result-helpers.js into a jsdom window whose clock is pinned to <epoch-ms>, runs each
 * site, and prints {caseName: {got, want}} as JSON. `want` comes from independent oracles: the
 * local calendar day of the pinned instant, built from Date parts, never from the helper.
 */
'use strict';
const fs = require('fs');
const path = require('path');
const { JSDOM } = require('jsdom');

const APP = path.join(__dirname, '..', '..');
const NOW = Number(process.argv[2]);
const read = (rel) => fs.readFileSync(path.join(APP, rel), 'utf8');

// --- independent oracles (node realm, same TZ as the page realm) ---
const pad = (n) => String(n).padStart(2, '0');
const nowLocal = new Date(NOW);
const localDay = (yearsBack, offsetDays) =>
	new Date(nowLocal.getFullYear() - yearsBack, nowLocal.getMonth(), nowLocal.getDate() + offsetDays);
const ymdOf = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const ymd = (offsetDays) => ymdOf(localDay(0, offsetDays));
const birthYmd = (years, offsetDays) => ymdOf(localDay(years, offsetDays));

// --- page-source helpers ---
// The SITE day the server renders into the page (#4583). null = the browser's own day, i.e. no
// difference between the two clocks; a case sets it to model a site in another zone.
let siteDayOverride = null;

function dejinja(src) {
	const out = src.replace(/\{\{((?:(?!\}\})[\s\S])*?)\}\}/g, (whole, inner) => {
		const body = inner.trim();
		if (/^frappe\.utils\.today\(\)\s*\|\s*tojson$/.test(body)) {
			return JSON.stringify(siteDayOverride || ymd(0));
		}
		if (/\|\s*tojson$/.test(body)) {
			return '""';
		}
		if (/\|\s*float$/.test(body)) {
			return '15';
		}
		const text = /^_\("((?:[^"\\]|\\.)*)"\)$/.exec(body);
		if (text) {
			return text[1];
		}
		throw new Error(`unhandled Jinja expression: ${whole}`);
	});
	if (/\{\{|\{%/.test(out)) {
		throw new Error('Jinja left in the extracted source');
	}
	return out;
}

// A function declaration from `function name(` (or `async function name(`) to its closing brace
// at the indentation the declaration starts at.
function cutFunction(src, name) {
	const marker = `function ${name}(`;
	let start = src.indexOf(marker);
	if (start < 0) {
		throw new Error(`function not found: ${name}`);
	}
	const lineStart = src.lastIndexOf('\n', start) + 1;
	const indent = /^[ \t]*/.exec(src.slice(lineStart))[0];
	if (src.slice(start - 6, start) === 'async ') {
		start -= 6;
	}
	const close = `\n${indent}}\n`;
	const end = src.indexOf(close, start);
	if (end < 0) {
		throw new Error(`end of function not found: ${name}`);
	}
	return src.slice(start, end + close.length);
}

function pageWindow(bodyHtml) {
	const dom = new JSDOM(`<!DOCTYPE html><body>${bodyHtml || ''}</body>`, { runScripts: 'outside-only' });
	const w = dom.window;
	// Pin the page realm's clock: `new Date()` and Date.now() are NOW; any other call is untouched.
	w.eval(`(() => {
		const RealDate = Date;
		class PinnedDate extends RealDate {
			constructor(...args) { if (args.length === 0) { super(${NOW}); } else { super(...args); } }
			static now() { return ${NOW}; }
		}
		window.Date = PinnedDate;
	})();`);
	w.__ = (s) => s;
	w.frappe = {
		provide(p) {
			let o = w;
			p.split('.').forEach((k) => {
				o[k] = o[k] || {};
				o = o[k];
			});
		},
		utils: { escape_html: (s) => s }
	};
	w.eval(read('public/js/utils/operation-result-helpers.js'));
	return w;
}

function load(w, rel, ...names) {
	const src = read(rel);
	for (const name of names) {
		w.eval(dejinja(cutFunction(src, name)));
	}
}

// --- sites ---
function bulkRetrieve(rel, fromYmd, siteYmd) {
	siteDayOverride = siteYmd || null;
	const w = pageWindow(`
		<input id="bulk-from-date"><input id="bulk-max-payments" value="250">
		<select id="bulk-payment-status"><option value="paid">paid</option></select>
		<select id="bulk-retrieval-mode"><option value="global_payments">g</option></select>`);
	w.document.getElementById('bulk-from-date').value = fromYmd;
	const alerts = [];
	const confirms = [];
	w.alert = (m) => alerts.push(m);
	w.confirm = (m) => {
		confirms.push(m);
		return false; // stop before any request
	};
	load(w, rel, 'bulkRetrieveAllMemberPayments');
	w.bulkRetrieveAllMemberPayments();
	siteDayOverride = null;
	const shown = /\((-?\d+) days ago\)/.exec(confirms[0] || '');
	return { alerts, daysBack: shown ? Number(shown[1]) : null };
}

// The bulk from-date the page pre-fills on DOMContentLoaded (#4594), by running the page's own handler.
function bulkDefaultFromDate(rel, siteYmd) {
	siteDayOverride = siteYmd || null;
	const src = read(rel);
	const start = src.indexOf(
		"document.addEventListener('DOMContentLoaded'",
		src.indexOf('bulk payment processor') - 200
	);
	const end = src.indexOf('\n});\n', start) + 5;
	const w = pageWindow('<input id="bulk-from-date">');
	w.console.log = () => {}; // the page logs its init; stdout carries the JSON result
	w.eval(dejinja(src.slice(start, end)));
	w.document.dispatchEvent(new w.Event('DOMContentLoaded'));
	siteDayOverride = null;
	return w.document.getElementById('bulk-from-date').value;
}

function testPaymentDueDate(dueYmd, siteYmd) {
	siteDayOverride = siteYmd || null;
	const w = pageWindow(`
		<input id="test-payment-amount" value="10"><input id="test-payment-description" value="test payment">
		<input id="test-payment-customer-id" value=""><input id="test-payment-due-date">`);
	w.document.getElementById('test-payment-due-date').value = dueYmd;
	const alerts = [];
	w.alert = (m) => alerts.push(m);
	let validated = false;
	w.showLoading = () => {
		validated = true;
		throw new Error('stop: validation passed'); // never reach the request
	};
	load(w, 'templates/pages/mollie_payments_debug.html', 'createTestPayment');
	try {
		w.createTestPayment();
	} catch (e) {
		if (!validated) {
			throw e;
		}
	}
	siteDayOverride = null;
	return { alerts, validated };
}

function adjustmentIndicator(effectiveYmd) {
	const w = pageWindow();
	const chain = {};
	for (const m of ['prop', 'text', 'attr', 'removeClass', 'addClass']) {
		chain[m] = () => chain;
	}
	w.feeDisplay = chain;
	w.submitBtn = chain;
	w.feeSlider = { attr: (k) => (k === 'min' ? '1' : '1000') };
	w.$ = (sel) => (sel === '#effective-date' ? { val: () => effectiveYmd, attr: () => ymd(0) } : chain);
	let message = null;
	w.updateApprovalIndicator = (_needed, m) => (message = m);
	const src = read('templates/pages/membership_adjustment.html');
	const start = src.indexOf('    function updateFeeDisplay(amount) {');
	const end = src.indexOf('    function updateApprovalIndicator(', start);
	if (start < 0 || end < 0) {
		throw new Error('updateFeeDisplay not found');
	}
	w.console.log = () => {}; // the page logs its init; stdout carries the JSON result
	w.eval(dejinja(src.slice(start, end)));
	w.updateFeeDisplay(20); // above the current fee (15), under the maximum: no approval, scheduled
	return message;
}

function plansFormatDate(value) {
	const w = pageWindow();
	load(w, 'templates/pages/payment_plans.html', 'formatDate');
	return w.formatDate(value);
}

const DASHBOARD = 'templates/pages/payment_dashboard.html';
const NL_LONG = { year: 'numeric', month: 'long', day: 'numeric' };

function dashboardFormatDate(value) {
	const w = pageWindow();
	load(w, DASHBOARD, 'formatDate');
	return w.formatDate(typeof value === 'number' ? new w.Date(value) : value);
}

const HISTORY = [
	{ date: '2026-01-01', status: 'Paid' },
	{ date: '2025-12-31', status: 'Paid' }
];

function dashboardFilter(year) {
	const w = pageWindow(`
		<select id="history-filter-year"><option value="">all</option><option value="2025">2025</option>
		<option value="2026">2026</option></select>
		<select id="history-filter-status"><option value="">all</option></select>`);
	w.eval(`var paymentHistory = ${JSON.stringify(HISTORY)};`);
	w.document.getElementById('history-filter-year').value = year;
	load(w, DASHBOARD, 'filterPayments');
	return w.filterPayments().map((p) => p.date);
}

async function dashboardYearOptions() {
	const w = pageWindow('<select id="history-filter-year"></select>');
	w.eval('var paymentHistory = [];');
	w.frappe.call = () => Promise.resolve({ message: HISTORY });
	w.renderPaymentHistory = () => {};
	const errors = [];
	w.console.error = (...a) => errors.push(a.map(String).join(' '));
	load(w, DASHBOARD, 'loadPaymentHistory');
	await w.loadPaymentHistory('MEMBER-1');
	if (errors.length) {
		throw new Error(errors.join('; '));
	}
	return [...w.document.querySelectorAll('#history-filter-year option')].map((o) => o.value);
}

function recreationDateClasses(dates) {
	const w = pageWindow(`
		<div id="validation_results_card" class="hidden"></div><div id="validation_summary"></div>
		<table><tbody id="validation_table_body"></tbody></table>
		<input type="checkbox" id="select_all"><button id="recreate_btn"></button>`);
	load(
		w,
		'templates/pages/mollie_subscription_recreation.html',
		'esc',
		'statusClass',
		'displayValidationResults',
		'updateRecreateButton'
	);
	w.displayValidationResults({
		total_rows: dates.length,
		results: dates.map((d, i) => ({
			status: 'valid',
			customer_id: `cst_${i}`,
			subscription_id: `sub_${i}`,
			current_next_invoice_date: d,
			planned_next_invoice_date: d
		}))
	});
	return [...w.document.querySelectorAll('#validation_table_body tr')].map(
		(row) => row.querySelector('td.date-past, td.date-future').className
	);
}

function memberJoinRequestsShown(requests) {
	const w = pageWindow();
	w.frappe.call = (opts) => opts.callback({ message: requests });
	w.create_member_request_card = (request) => {
		const card = w.document.createElement('div');
		card.setAttribute('data-request', request.name);
		return card;
	};
	let injected = null;
	w.inject_member_requests_safely = (_frm, container) => (injected = container);
	load(w, 'verenigingen/doctype/member/member.js', 'display_chapter_join_requests');
	w.display_chapter_join_requests({ doc: { name: 'MEMBER-1' } });
	return injected ? [...injected.querySelectorAll('[data-request]')].map((c) => c.getAttribute('data-request')) : [];
}

function counterAge(value) {
	const w = pageWindow();
	load(w, 'public/js/member_counter.js', 'calculate_age');
	return w.calculate_age(value);
}

function applicationAges(value) {
	const w = pageWindow();
	w.console.warn = () => {};
	// Classes declared by eval'd code are scoped to that eval: hand the two step classes out.
	w.eval(`${read('public/js/membership_application.js')}\n;window.__steps4513 = { PersonalInfoStep, PaymentStep };`);
	const { PersonalInfoStep, PaymentStep } = w.__steps4513;
	return {
		personalInfoStep: PersonalInfoStep.prototype.calculateAge.call({}, value),
		paymentStep: PaymentStep.prototype.calculateAge.call({}, value)
	};
}

function helperParts(value) {
	const w = pageWindow();
	if (typeof w.verenigingen.utils.parseLocalDate !== 'function') {
		return 'parseLocalDate is missing';
	}
	const d = w.verenigingen.utils.parseLocalDate(value);
	return d && [d.getFullYear(), d.getMonth() + 1, d.getDate(), d.getHours(), d.getMinutes()];
}

// --- cases ---
async function main() {
	const out = {};
	const add = (name, got, want) => (out[name] = { got, want });
	const thirtyOneOct = (() => {
		// A from-date across the US/EU autumn clock change when the pinned day is mid-December.
		const d = new Date(nowLocal.getFullYear(), 9, 31);
		const today = localDay(0, 0);
		// Calendar-day count in pure UTC arithmetic, which has no clock change to round away.
		const utcDays = (x) => Date.UTC(x.getFullYear(), x.getMonth(), x.getDate()) / 864e5;
		return { ymd: ymdOf(d), days: utcDays(today) - utcDays(d) };
	})();

	add('helper: a date-only string is that local midnight', helperParts('2026-01-01'), [2026, 1, 1, 0, 0]);
	add('helper: a mid-month date keeps its day', helperParts(ymd(1)), [
		localDay(0, 1).getFullYear(),
		localDay(0, 1).getMonth() + 1,
		localDay(0, 1).getDate(),
		0,
		0
	]);

	for (const rel of [
		'templates/pages/mollie_payment_processing.html',
		'templates/pages/mollie_payments_debug.html'
	]) {
		add(`${rel} bulk from-date yesterday is 1 day back`, bulkRetrieve(rel, ymd(-1)), { alerts: [], daysBack: 1 });
		add(`${rel} bulk from-date 10 days ago is 10 days back`, bulkRetrieve(rel, ymd(-10)), {
			alerts: [],
			daysBack: 10
		});
		add(`${rel} bulk from-date today is refused as not in the past`, bulkRetrieve(rel, ymd(0)), {
			alerts: ['Please select a date in the past'],
			daysBack: null
		});
		add(
			`${rel} bulk from-date across the autumn clock change counts calendar days`,
			bulkRetrieve(rel, thirtyOneOct.ymd),
			{
				alerts: [],
				daysBack: thirtyOneOct.days
			}
		);
	}

	// #4594: the server measures days_back from the SITE day (add_days(today(), -days_back)), so the
	// browser's day must not decide the count or the "not in the past" refusal.
	const SITE_DAY_AHEAD = ymd(1);
	const SITE_DAY_BEHIND = ymd(-1);
	for (const rel of [
		'templates/pages/mollie_payment_processing.html',
		'templates/pages/mollie_payments_debug.html'
	]) {
		add(
			`#4594 ${rel} site a day ahead: from-date 10 days before the browser day is 11 days back`,
			bulkRetrieve(rel, ymd(-10), SITE_DAY_AHEAD),
			{ alerts: [], daysBack: 11 }
		);
		add(
			`#4594 ${rel} site a day ahead: the browser day is already in the past`,
			bulkRetrieve(rel, ymd(0), SITE_DAY_AHEAD),
			{ alerts: [], daysBack: 1 }
		);
		add(
			`#4594 ${rel} site a day behind: from-date 10 days before the browser day is 9 days back`,
			bulkRetrieve(rel, ymd(-10), SITE_DAY_BEHIND),
			{ alerts: [], daysBack: 9 }
		);
		add(
			`#4594 ${rel} site a day behind: the browser yesterday is the site day, refused`,
			bulkRetrieve(rel, ymd(-1), SITE_DAY_BEHIND),
			{ alerts: ['Please select a date in the past'], daysBack: null }
		);
		add(
			`#4594 ${rel} default from-date is 30 days before the site day (site ahead)`,
			bulkDefaultFromDate(rel, SITE_DAY_AHEAD),
			ymd(-29)
		);
		add(
			`#4594 ${rel} default from-date is 30 days before the site day (site behind)`,
			bulkDefaultFromDate(rel, SITE_DAY_BEHIND),
			ymd(-31)
		);
	}

	add('mollie_payments_debug test payment due tomorrow is accepted', testPaymentDueDate(ymd(1)), {
		alerts: [],
		validated: true
	});
	add('mollie_payments_debug test payment due today is refused', testPaymentDueDate(ymd(0)), {
		alerts: ['Due date must be at least tomorrow'],
		validated: false
	});
	add('mollie_payments_debug test payment due in 100 days is accepted', testPaymentDueDate(ymd(100)), {
		alerts: [],
		validated: true
	});
	add('mollie_payments_debug test payment due in 101 days is refused', testPaymentDueDate(ymd(101)), {
		alerts: ['Due date cannot be more than 100 days from now'],
		validated: false
	});

	// #4583: the browser's day and the site's day differ (a browser in another zone, or the hours
	// around midnight between two zones). The input bounds and the server use the SITE day, so the
	// pre-check must too. The existing cases above have both clocks on the same day.
	const SITE_AHEAD = ymd(1);
	const SITE_BEHIND = ymd(-1);
	const DUE_REFUSED_EARLY = ['Due date must be at least tomorrow'];
	const DUE_REFUSED_LATE = ['Due date cannot be more than 100 days from now'];
	add(
		'#4583 site a day ahead: the browser-tomorrow is the site today, refused',
		testPaymentDueDate(ymd(1), SITE_AHEAD),
		{
			alerts: DUE_REFUSED_EARLY,
			validated: false
		}
	);
	add('#4583 site a day ahead: the site tomorrow is accepted', testPaymentDueDate(ymd(2), SITE_AHEAD), {
		alerts: [],
		validated: true
	});
	add('#4583 site a day ahead: site+100 days is accepted', testPaymentDueDate(ymd(101), SITE_AHEAD), {
		alerts: [],
		validated: true
	});
	add(
		'#4583 site a day behind: the browser-today is the site tomorrow, accepted',
		testPaymentDueDate(ymd(0), SITE_BEHIND),
		{
			alerts: [],
			validated: true
		}
	);
	add('#4583 site a day behind: site+100 days is accepted', testPaymentDueDate(ymd(99), SITE_BEHIND), {
		alerts: [],
		validated: true
	});
	add('#4583 site a day behind: site+101 days is refused', testPaymentDueDate(ymd(100), SITE_BEHIND), {
		alerts: DUE_REFUSED_LATE,
		validated: false
	});

	add(
		'membership_adjustment shows the chosen effective day',
		adjustmentIndicator(ymd(6)),
		`No Approval Required - Effective ${localDay(0, 6).toLocaleDateString()}`
	);
	add(
		'membership_adjustment with a cleared effective date shows no day',
		adjustmentIndicator(''),
		'No Approval Required'
	);

	add('payment_plans formatDate shows the server day', plansFormatDate('2026-03-15'), '15/03/2026');
	add('payment_plans formatDate of an empty value is empty', plansFormatDate(''), '');

	add(
		'payment_dashboard formatDate shows the server day',
		dashboardFormatDate('2026-03-15'),
		new Date(2026, 2, 15).toLocaleDateString('nl-NL', NL_LONG)
	);
	add(
		'payment_dashboard formatDate still formats a Date (the retry modal passes new Date())',
		dashboardFormatDate(NOW),
		new Date(NOW).toLocaleDateString('nl-NL', NL_LONG)
	);
	add('payment_dashboard year filter 2026 keeps the 1 January payment', dashboardFilter('2026'), ['2026-01-01']);
	add('payment_dashboard year filter 2025 keeps the 31 December payment', dashboardFilter('2025'), ['2025-12-31']);
	add('payment_dashboard year options come from the server days', await dashboardYearOptions(), ['', '2026', '2025']);

	add(
		'mollie_subscription_recreation flags yesterday past and tomorrow future',
		recreationDateClasses([ymd(-1), ymd(1)]),
		['date-past', 'date-future']
	);

	add(
		'member.js shows a join request approved 6 days ago and hides one approved 8 days ago',
		memberJoinRequestsShown([
			{ name: 'R6', status: 'Approved', review_date: ymd(-6) },
			{ name: 'R8', status: 'Approved', review_date: ymd(-8) },
			{ name: 'RP', status: 'Pending' }
		]),
		['R6', 'RP']
	);

	add('member_counter age: 16th birthday tomorrow is 15', counterAge(birthYmd(16, 1)), 15);
	add('member_counter age: 16th birthday today is 16', counterAge(birthYmd(16, 0)), 16);
	add('member_counter age: no birth date is null', counterAge(''), null);

	add('membership_application ages: 16th birthday tomorrow is 15', applicationAges(birthYmd(16, 1)), {
		personalInfoStep: 15,
		paymentStep: 15
	});
	add('membership_application ages: 16th birthday today is 16', applicationAges(birthYmd(16, 0)), {
		personalInfoStep: 16,
		paymentStep: 16
	});
	add('membership_application ages: born tomorrow is a future date', applicationAges(ymd(1)), {
		personalInfoStep: -1,
		paymentStep: 0
	});
	add('membership_application ages: empty', applicationAges(''), { personalInfoStep: 0, paymentStep: 0 });

	process.stdout.write(JSON.stringify(out));
}

main().catch((e) => {
	process.stderr.write(String((e && e.stack) || e));
	process.exit(1);
});
