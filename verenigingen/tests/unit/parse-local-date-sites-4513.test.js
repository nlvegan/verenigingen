/**
 * #4513 (class of #4292/#4507): `new Date('YYYY-MM-DD')` is UTC midnight, i.e. the PREVIOUS local
 * day anywhere west of UTC. Date-only values (date inputs, Frappe Date fields, Mollie dates) must be
 * read as the local calendar day through verenigingen.utils.parseLocalDate (or, for ages,
 * completedAgeYears, which uses it).
 *
 * Every site is run for real in a child process with TZ pinned (CI runs Jest in UTC, where a UTC
 * parse is invisible, and a zone cannot be switched inside a Jest process): the page functions are
 * cut out of their templates/scripts and run in jsdom with the real helper, the clock pinned to
 * 2026-12-15T02:00Z (21:00 the evening before in New York, so the UTC day and the local day
 * differ). America/New_York is the zone that bites; UTC and Pacific/Kiritimati (UTC+14) are
 * controls that the local reading does not break the zones where the old code happened to work.
 * The cases and their oracles are in parse-local-date-4513.child.js.
 */
const path = require('path');
const { execFileSync } = require('child_process');

global.frappe = global.frappe || {};
global.frappe.provide = function provide(p) {
	let obj = global;
	for (const part of p.split('.')) {
		obj[part] = obj[part] || {};
		obj = obj[part];
	}
	return obj;
};
// require (not eval) so the helper is instrumented for the coverage gate.
require('../../public/js/utils/operation-result-helpers.js');

const CHILD = path.join(__dirname, 'parse-local-date-4513.child.js');
const PINNED = Date.UTC(2026, 11, 15, 2, 0);
const ZONES = ['America/New_York', 'UTC', 'Pacific/Kiritimati'];
// Pinned so a case that stops being emitted cannot pass by disappearing.
const CASE_COUNT = 47; // 38 base - 3 (#4608) + 12 (#4611)

function runInZone(tz) {
	const out = execFileSync(process.execPath, [CHILD, String(PINNED)], {
		env: { ...process.env, TZ: tz },
		encoding: 'utf8'
	});
	return JSON.parse(out);
}

describe.each(ZONES)('date-only values read as the local day, TZ=%s (#4513)', (tz) => {
	const results = runInZone(tz);
	const cases = Object.entries(results);

	it('ran every case', () => {
		expect(cases).toHaveLength(CASE_COUNT);
	});

	it.each(cases)('%s', (_name, { got, want }) => {
		expect(got).toEqual(want);
	});
});

describe('verenigingen.utils.parseLocalDate (#4513)', () => {
	const parse = (v) => global.verenigingen.utils.parseLocalDate(v);
	const parts = (d) => [d.getFullYear(), d.getMonth() + 1, d.getDate(), d.getHours(), d.getMinutes()];

	it('returns local midnight of the given calendar day', () => {
		expect(parts(parse('2026-03-15'))).toEqual([2026, 3, 15, 0, 0]);
		expect(parts(parse('2024-02-29'))).toEqual([2024, 2, 29, 0, 0]);
		expect(parts(parse('2026-12-31'))).toEqual([2026, 12, 31, 0, 0]);
	});

	it('returns a new Date each call', () => {
		expect(parse('2026-03-15')).not.toBe(parse('2026-03-15'));
	});

	it.each([
		['a rolled-over day', '2026-02-30'],
		['month 13', '2026-13-01'],
		['a two-digit year (Date maps it to 19xx)', '0050-01-01'],
		['unpadded parts', '2026-3-5'],
		['a datetime', '2026-03-15 10:00:00'],
		['an ISO instant', '2026-03-15T10:00:00Z'],
		['surrounding space', ' 2026-03-15'],
		['empty', ''],
		['null', null],
		['undefined', undefined],
		['a number', 20260315],
		['a Date', new Date(2026, 2, 15)]
	])('returns null for %s', (_label, value) => {
		expect(parse(value)).toBeNull();
	});
});
