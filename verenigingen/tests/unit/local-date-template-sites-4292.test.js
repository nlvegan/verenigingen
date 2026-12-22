/* global describe, it, expect, afterEach, beforeEach, jest */
/**
 * #4292 (class of #4244/#4272): portal templates must prefill and bound date inputs with the
 * LOCAL calendar day, not `toISOString().split('T')[0]` (the UTC day, which is yesterday or
 * tomorrow for an hour or more every day on any non-UTC browser).
 *
 * A zone cannot be switched from inside a Jest process; these assertions bite when the file
 * runs under a non-UTC zone: TZ=Europe/Amsterdam, TZ=America/New_York, TZ=Pacific/Kiritimati.
 * The clock is pinned to every half hour of one UTC day, which covers the hour after local
 * midnight and every hour where the local and UTC dates differ.
 *
 * Coverage boundary: the helper is tested directly; www/dues-coverage-manager.html is run for
 * real (its Jinja-free inline script is loaded into jsdom). The other templates embed Jinja in
 * the page, so their scripts cannot be loaded here: a source scan guards them against the UTC
 * expression, and says so rather than pretending to execute them.
 */
const fs = require('fs');
const path = require('path');

global.frappe = global.frappe || {};
global.frappe.provide = function provide(p) {
	let obj = global;
	for (const part of p.split('.')) {
		obj[part] = obj[part] || {};
		obj = obj[part];
	}
	return obj;
};
require('../../public/js/utils/operation-result-helpers.js');

const HALF_HOURS = Array.from({ length: 48 }, (_, i) => Date.UTC(2026, 11, 14, 0, i * 30));
const LABELLED = HALF_HOURS.map((t) => [new Date(t).toISOString(), t]);

// Independent oracle: the runtime's own rendering of the local calendar day (en-CA is Y-M-D).
const oracleLocalYmd = (d) => d.toLocaleDateString('en-CA');
// Independent oracle for calendar arithmetic: pure UTC maths on a Y-M-D string.
const utcYmdPlus = (ymd, days) => {
	const [y, m, d] = ymd.split('-').map(Number);
	return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10);
};

describe('verenigingen.utils.localDateString (#4292)', () => {
	afterEach(() => jest.useRealTimers());

	it.each(LABELLED)('defaults to the local day of "now" at %s', (_l, instant) => {
		jest.useFakeTimers().setSystemTime(instant);
		expect(global.verenigingen.utils.localDateString()).toBe(oracleLocalYmd(new Date()));
	});

	it.each(LABELLED)('formats a given Date and applies calendar-day offsets at %s', (_l, instant) => {
		jest.useFakeTimers().setSystemTime(instant);
		const fn = global.verenigingen.utils.localDateString;
		const today = oracleLocalYmd(new Date());
		expect(fn(new Date())).toBe(today);
		expect(fn(new Date(), 1)).toBe(utcYmdPlus(today, 1));
		expect(fn(new Date(), -30)).toBe(utcYmdPlus(today, -30));
		expect(fn(new Date(), 100)).toBe(utcYmdPlus(today, 100));
	});

	it('keeps a local date constructed at local midnight on that same day', () => {
		const fn = global.verenigingen.utils.localDateString;
		expect(fn(new Date(2026, 11, 15, 0, 5))).toBe('2026-12-15');
		expect(fn(new Date(2026, 11, 15, 23, 55))).toBe('2026-12-15');
	});
});

describe('www/dues-coverage-manager.html date range (#4292), real inline script in jsdom', () => {
	const html = fs.readFileSync(path.join(__dirname, '../../www/dues-coverage-manager.html'), 'utf8');
	const scripts = [...html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script\b[^>]*>/gi)].map((m) => m[1]);
	const pageScript = scripts.find((s) => s.includes('filter-from-date'));

	beforeEach(() => {
		document.body.innerHTML = `
			<select id="filter-severity"></select><select id="filter-show-only"></select>
			<input id="filter-from-date"><input id="filter-to-date">`;
		// eslint-disable-next-line no-eval -- the page script declares globals (clearFilters) by design
		window.eval(pageScript);
		document.dispatchEvent(new Event('DOMContentLoaded'));
	});
	afterEach(() => jest.useRealTimers());

	const expectedRange = () => {
		const now = new Date();
		const today = oracleLocalYmd(now);
		const [y, m, d] = today.split('-');
		return { from: `${Number(y) - 1}-${m}-${d}`, to: today };
	};
	const inputs = () => [
		document.getElementById('filter-from-date').value,
		document.getElementById('filter-to-date').value
	];

	it('found the page script', () => {
		expect(pageScript).toBeTruthy();
	});

	it.each(LABELLED)('prefills the local 12-month range on load at %s', (_l, instant) => {
		jest.useFakeTimers().setSystemTime(instant);
		document.getElementById('filter-from-date').value = '';
		document.dispatchEvent(new Event('DOMContentLoaded'));
		const { from, to } = expectedRange();
		expect(inputs()).toEqual([from, to]);
	});

	it.each(LABELLED)('clearFilters() resets to the local range at %s', (_l, instant) => {
		jest.useFakeTimers().setSystemTime(instant);
		document.getElementById('filter-from-date').value = '1999-01-01';
		document.getElementById('filter-to-date').value = '1999-01-02';
		window.clearFilters();
		const { from, to } = expectedRange();
		expect(inputs()).toEqual([from, to]);
	});
});

describe('verenigingen.utils.localDateString across an EU DST change (#4292)', () => {
	// Local-constructed dates, so the expectation does not depend on the zone: only a zone with
	// a DST change on these days (Europe/Amsterdam) can tell "+1 calendar day" from "+24 hours".
	const fn = () => global.verenigingen.utils.localDateString;

	it('+1 day from the evening before the 25-hour fall-back day', () => {
		expect(fn()(new Date(2026, 9, 24, 23, 30), 1)).toBe('2026-10-25');
		expect(fn()(new Date(2026, 9, 24, 0, 30), 1)).toBe('2026-10-25');
	});

	it('+1 and +2 days from the evening before the 23-hour spring-forward day', () => {
		expect(fn()(new Date(2027, 2, 27, 23, 30), 1)).toBe('2027-03-28');
		expect(fn()(new Date(2027, 2, 27, 23, 30), 2)).toBe('2027-03-29');
		expect(fn()(new Date(2027, 2, 28, 0, 30), -1)).toBe('2027-03-27');
	});

	it('does not modify the Date it is given', () => {
		const d = new Date(2027, 2, 27, 23, 30);
		fn()(d, 5);
		expect(d.getTime()).toBe(new Date(2027, 2, 27, 23, 30).getTime());
	});
});

describe('mollie_payments_debug.html due-date bounds follow the SITE day (#4292), real handler in jsdom', () => {
	const src = fs.readFileSync(path.join(__dirname, '../../templates/pages/mollie_payments_debug.html'), 'utf8');
	const start = src.indexOf('// Initialize default date for bulk payment processor');
	const end = src.indexOf('</script>', start);
	const SITE_DAY = '2026-12-14';

	afterEach(() => jest.useRealTimers());

	it.each(LABELLED)('min/max come from the server day, not the browser clock at %s', (_l, instant) => {
		jest.useFakeTimers().setSystemTime(instant);
		const handler = src
			.slice(start, end)
			.replace(/\{\{\s*frappe\.utils\.today\(\)\|tojson\s*\}\}/, JSON.stringify(SITE_DAY));
		expect(handler).toContain(JSON.stringify(SITE_DAY));
		document.body.innerHTML = '<input id="bulk-from-date"><input type="date" id="test-payment-due-date">';
		// A document shim captures this page's own DOMContentLoaded handler, so listeners that
		// other describes left on the real document do not run against this page's inputs.
		let onReady;
		const shim = {
			addEventListener: (_evt, fn) => (onReady = fn),
			getElementById: (id) => document.getElementById(id)
		};
		// eslint-disable-next-line no-new-func -- runs the page's own handler against the shim
		new Function('document', handler)(shim);
		onReady();
		const due = document.getElementById('test-payment-due-date');
		expect([due.min, due.max]).toEqual(['2026-12-15', '2027-03-24']);
		// #4594: the bulk from-date default is also 30 days before the SITE day
		expect(document.getElementById('bulk-from-date').value).toBe('2026-11-14');
	});
});

describe('templates no longer format a local-clock date as the UTC day (#4292)', () => {
	const root = path.join(__dirname, '../..');
	// [file, number of verenigingen.utils.localDateString( calls, server-day marker(s) it must read]
	const sites = [
		['templates/pages/chapter_dashboard.html', 1, []],
		['templates/pages/mollie_payment_processing.html', 1, ['parseLocalDate({{ frappe.utils.today()|tojson }})']],
		['templates/pages/mollie_payments_debug.html', 5, ['const siteToday = {{ frappe.utils.today()|tojson }};']],
		['templates/pages/membership_adjustment.html', 0, ["$('#effective-date').attr('min')"]],
		['templates/pages/volunteer/expense_claim_new.html', 0, ['return {{ frappe.utils.today()|tojson }};']],
		['templates/pages/volunteer-portal/expense_claim_new.html', 0, ['return {{ frappe.utils.today()|tojson }};']],
		['templates/pages/volunteer/expenses.html', 0, ["$('#expense_date').attr('max')"]],
		['www/dues-coverage-manager.html', 4, []]
	];
	// Any way to read the UTC day: toISOString, toJSON, getUTC*. No regex over the exact idiom,
	// so slice/substring/substr/split/replace variants cannot slip past.
	const UTC_API = /toISOString\(|toJSON\(|getUTC/;

	it('the scan can see what it forbids (control)', () => {
		for (const bad of [
			"d.toISOString().split('T')[0]",
			'd.toISOString().slice(0, 10)',
			'd.toISOString().substr(0, 10)',
			"d.toISOString().replace(/T.*/, '')",
			"d.toJSON().split('T')[0]",
			'`${d.getUTCFullYear()}-${d.getUTCMonth()}`'
		]) {
			expect(UTC_API.test(bad)).toBe(true);
		}
		expect(UTC_API.test('verenigingen.utils.localDateString()')).toBe(false);
	});

	it.each(sites)('%s: no UTC API, %i helper call(s), reads the server day', (rel, calls, markers) => {
		const src = fs.readFileSync(path.join(root, rel), 'utf8');
		expect(UTC_API.test(src)).toBe(false);
		expect(src.split('verenigingen.utils.localDateString(').length - 1).toBe(calls);
		for (const marker of markers) {
			expect(src).toContain(marker);
		}
	});
});
