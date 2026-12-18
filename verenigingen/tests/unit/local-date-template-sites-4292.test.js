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
	const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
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

describe('templates no longer format a local-clock date as the UTC day (#4292)', () => {
	const root = path.join(__dirname, '../..');
	const files = [
		'templates/pages/chapter_dashboard.html',
		'templates/pages/mollie_payment_processing.html',
		'templates/pages/mollie_payments_debug.html',
		'templates/pages/membership_adjustment.html',
		'templates/pages/volunteer/expense_claim_new.html',
		'templates/pages/volunteer-portal/expense_claim_new.html',
		'templates/pages/volunteer/expenses.html',
		'www/dues-coverage-manager.html'
	];
	const UTC_DAY =
		/toISOString\(\)\s*\.\s*(split\(\s*['"]T['"]\s*\)\s*\[0\]|slice\(\s*0\s*,\s*10\s*\)|substring\(\s*0\s*,\s*10\s*\))/;

	it('the scan can see the expression it forbids (control)', () => {
		expect(UTC_DAY.test("x = new Date().toISOString().split('T')[0];")).toBe(true);
		expect(UTC_DAY.test('x = d.toISOString().slice(0, 10)')).toBe(true);
		expect(UTC_DAY.test('x = verenigingen.utils.localDateString()')).toBe(false);
	});

	it.each(files)('%s uses the local-date helper', (rel) => {
		const src = fs.readFileSync(path.join(root, rel), 'utf8');
		expect(UTC_DAY.test(src)).toBe(false);
		expect(src).toContain('verenigingen.utils.localDateString');
	});
});
