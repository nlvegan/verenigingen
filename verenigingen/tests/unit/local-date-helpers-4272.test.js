/* global describe, it, expect, afterEach, jest */
/**
 * #4272 (class of #4244): date strings in Jest tests and mocks must be LOCAL calendar days,
 * like the "YYYY-MM-DD" strings Frappe sends, not `toISOString().split('T')[0]` (the UTC day).
 *
 * A zone cannot be switched from inside a Jest process, so these assertions bite when the
 * file runs under a non-UTC zone: TZ=Europe/Amsterdam, TZ=America/New_York,
 * TZ=Pacific/Kiritimati. The sweeps pin the clock to every half hour of one UTC day, which
 * covers the hour after local midnight and every hour where local and UTC dates differ.
 */
const { createFrappeMock } = require('../setup/frappe-mocks');
const { localYmd, localYmdOffset, toLocalDate } = require('../setup/local-date');

const HALF_HOURS = Array.from({ length: 48 }, (_, i) => Date.UTC(2026, 11, 14, 0, i * 30));

// Independent oracle: the runtime's own rendering of the local calendar day (en-CA is Y-M-D).
const oracleLocalYmd = (d) => d.toLocaleDateString('en-CA');
// Independent oracle for calendar arithmetic: pure UTC maths on a Y-M-D string.
const utcYmdPlus = (ymd, days) => {
	const [y, m, d] = ymd.split('-').map(Number);
	return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10);
};

describe('local-date test helpers (#4272)', () => {
	afterEach(() => {
		jest.useRealTimers();
	});

	it.each(HALF_HOURS.map((t) => [new Date(t).toISOString(), t]))(
		'localYmd / localYmdOffset follow the local day at %s',
		(_label, instant) => {
			jest.useFakeTimers().setSystemTime(instant);
			const today = oracleLocalYmd(new Date());

			expect(localYmd(new Date())).toBe(today);
			expect(localYmdOffset(0)).toBe(today);
			expect(localYmdOffset(1)).toBe(utcYmdPlus(today, 1));
			expect(localYmdOffset(-30)).toBe(utcYmdPlus(today, -30));
		}
	);

	it('toLocalDate reads a bare Y-M-D as a local day and passes other input through', () => {
		const d = toLocalDate('2026-12-15');
		expect([d.getFullYear(), d.getMonth(), d.getDate(), d.getHours()]).toEqual([2026, 11, 15, 0]);
		expect(toLocalDate('2026-12-15 10:30:00').getHours()).toBe(10);
		expect(toLocalDate(new Date(2026, 11, 15, 0, 30)).getDate()).toBe(15);
	});
});

describe('frappe-mocks date utilities are local-calendar correct (#4272)', () => {
	const frappe = createFrappeMock();

	it('add_days steps one calendar day for every day of a DST-crossing year', () => {
		const bad = [];
		for (let i = 0; i < 366; i++) {
			const start = utcYmdPlus('2026-01-01', i);
			for (const days of [1, 2, -1, 30]) {
				const expected = utcYmdPlus(start, days);
				for (const fn of [frappe.utils.add_days, frappe.datetime.add_days]) {
					if (fn(start, days) !== expected) {
						bad.push(`${start}${days > 0 ? '+' : ''}${days}: ${fn(start, days)} != ${expected}`);
					}
				}
			}
		}
		expect(bad).toEqual([]);
	});

	it('add_days handles a spring-forward weekend explicitly (control for the sweep)', () => {
		expect(frappe.datetime.add_days('2026-03-28', 2)).toBe('2026-03-30');
		expect(frappe.datetime.add_days('2026-03-07', 2)).toBe('2026-03-09');
	});

	it('add_to_date adds calendar days, months and years to a Y-M-D', () => {
		expect(frappe.datetime.add_to_date('2026-03-28', { days: 2 })).toBe('2026-03-30');
		expect(frappe.datetime.add_to_date('2026-03-07', { days: 2 })).toBe('2026-03-09');
		expect(frappe.datetime.add_to_date('2026-01-15', { months: 1 })).toBe('2026-02-15');
		expect(frappe.datetime.add_to_date('2026-10-26', { years: 1 })).toBe('2027-10-26');
	});

	it.each(HALF_HOURS.map((t) => [new Date(t).toISOString(), t]))(
		'obj_to_str renders the local day of a Date at %s',
		(_label, instant) => {
			const d = new Date(instant);
			expect(frappe.datetime.obj_to_str(d)).toBe(oracleLocalYmd(d));
		}
	);

	it('obj_to_str right after local midnight is that local day (the 00:30 case)', () => {
		expect(frappe.datetime.obj_to_str(new Date(2026, 11, 15, 0, 30))).toBe('2026-12-15');
	});

	it('str_to_obj reads a bare date as that local day, so obj_to_str round-trips it', () => {
		const bad = [];
		for (let i = 0; i < 366; i++) {
			const ymd = utcYmdPlus('2026-01-01', i);
			const back = frappe.datetime.obj_to_str(frappe.datetime.str_to_obj(ymd));
			if (back !== ymd) bad.push(`${ymd} -> ${back}`);
		}
		expect(bad).toEqual([]);
		expect(frappe.datetime.str_to_obj('2026-12-15').getDate()).toBe(15);
	});
});
