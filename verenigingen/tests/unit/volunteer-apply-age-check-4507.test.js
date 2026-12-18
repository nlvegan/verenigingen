/* global describe, it, expect, afterEach, jest */
/* eslint-disable no-eval -- evaluates the real template/helper source in jsdom, as staff-pages-xss-escaping.test.js does */
/**
 * #4507: the volunteer/apply.html birth-date handler declared `const age` and later did
 * `age--` (TypeError for every birthday still ahead this year) and parsed the date with
 * `new Date('YYYY-MM-DD')`, which is UTC midnight (the previous day west of UTC).
 *
 * The REAL inline handler is cut out of the template (Jinja substituted) and run in jsdom
 * with the REAL operation-result-helpers.js, which the page loads through web_include_js.
 * The server rule it must agree with: AgeValidator.validate_age -> completed_years(birth,
 * getdate(today())), i.e. completed calendar years on the site's day, refused below
 * minimum_volunteer_age. The browser's local day is the closest client-side match.
 *
 * A zone cannot be switched inside a Jest process; run with TZ=America/New_York,
 * TZ=Europe/Amsterdam and TZ=Pacific/Kiritimati. The sweep pins the clock to every half
 * hour of one UTC day, so every hour where the local and UTC dates differ is covered.
 */
const fs = require('fs');
const path = require('path');

const APP = path.join(__dirname, '..', '..');
const TEMPLATE = fs.readFileSync(path.join(APP, 'templates/pages/volunteer/apply.html'), 'utf8');
const HELPERS_PATH = path.join(APP, 'public/js/utils/operation-result-helpers.js');

const HALF_HOURS = Array.from({ length: 48 }, (_, i) => Date.UTC(2026, 11, 14, 0, i * 30));

// The handler block: from the "Age validation" comment to the end of the inline script.
function handlerSource(minimumAge) {
	const start = TEMPLATE.indexOf('// Age validation');
	const end = TEMPLATE.indexOf('</script>', start);
	expect(start).toBeGreaterThan(-1);
	return TEMPLATE.slice(start, end)
		.replace(/\{\{ \(minimum_volunteer_age or 0\)\|int \}\}/g, String(minimumAge))
		.replace(/\{\{ _\("(.*?)"\) \}\}/g, '$1');
}

// Independent oracles: the runtime's rendering of the local day, and plain Y-M-D arithmetic.
const localYmd = (d) => d.toLocaleDateString('en-CA');
function shiftYmd(ymd, years, days) {
	const [y, m, d] = ymd.split('-').map(Number);
	return new Date(Date.UTC(y + years, m - 1, d + days)).toISOString().slice(0, 10);
}

function mount(minimumAge) {
	document.body.innerHTML = '<input name="birth_date" type="date">';
	window.alert = jest.fn();
	window.frappe = window.frappe || {};
	window.frappe.provide = (p) => {
		let o = window;
		p.split('.').forEach((k) => {
			o[k] = o[k] || {};
			o = o[k];
		});
	};
	// require (not eval) so the helpers are instrumented for the coverage gate.
	jest.isolateModules(() => {
		require('../../public/js/utils/operation-result-helpers.js');
	});
	const errors = [];
	// jsdom reports an exception thrown inside a listener to the virtual console, which
	// jest forwards to console.error ("Uncaught [TypeError: ...]"); the window 'error' event
	// is not delivered to the jest-side window.
	jest.spyOn(console, 'error').mockImplementation((err) => errors.push(String((err && err.message) || err)));
	window.eval(handlerSource(minimumAge));
	return errors;
}

function enter(birthYmd) {
	const input = document.querySelector('input[name="birth_date"]');
	input.value = birthYmd;
	input.dispatchEvent(new window.Event('change'));
	return input;
}

describe('volunteer/apply.html birth-date check (#4507)', () => {
	afterEach(() => {
		jest.restoreAllMocks();
		jest.useRealTimers();
	});

	it.each(HALF_HOURS.map((t) => [new Date(t).toISOString(), t]))(
		'accepts at and over the minimum, refuses under it, never throws (%s)',
		(_label, instant) => {
			jest.useFakeTimers().setSystemTime(instant);
			const today = localYmd(new Date());
			const MIN = 16;
			const errors = mount(MIN);
			const cases = [
				// [label, birth date, accepted?]
				['exactly the minimum today', shiftYmd(today, -MIN, 0), true],
				['birthday tomorrow (still under)', shiftYmd(today, -MIN, 1), false],
				['birthday yesterday (over)', shiftYmd(today, -MIN, -1), true],
				['well over', shiftYmd(today, -40, 0), true],
				['well under', shiftYmd(today, -5, 0), false]
			];
			for (const [label, birth, accepted] of cases) {
				window.alert.mockClear();
				const input = enter(birth);
				expect([label, errors.map(String)]).toEqual([label, []]); // no TypeError from the handler
				expect([label, input.value === '']).toEqual([label, !accepted]);
				expect([label, window.alert.mock.calls.length]).toEqual([label, accepted ? 0 : 1]);
			}
			expect(errors).toEqual([]);
		}
	);

	it('birthday later / earlier in the year around the minimum', () => {
		jest.useFakeTimers().setSystemTime(new Date(2026, 5, 15, 12, 0)); // local 15 June 2026
		const errors = mount(20);
		expect(enter('2006-12-31').value).toBe(''); // turns 20 in December: age 19, refused
		expect(enter('2006-06-16').value).toBe(''); // turns 20 tomorrow: refused
		expect(enter('2006-06-15').value).toBe('2006-06-15'); // exactly 20 today
		expect(enter('2006-01-01').value).toBe('2006-01-01'); // earlier in the year: 20
		expect(errors).toEqual([]);
	});

	it('control: minimum 0/unset does no client-side check at all', () => {
		jest.useFakeTimers().setSystemTime(new Date(2026, 5, 15, 12, 0));
		const errors = mount(0);
		const spy = jest.spyOn(window.verenigingen.utils, 'completedAgeYears');
		window.completedAgeYears = spy;
		expect(enter('2026-06-14').value).toBe('2026-06-14');
		expect(spy).toHaveBeenCalledTimes(1); // the listener IS attached; minimum 0 is why nothing is refused
		expect(window.alert).not.toHaveBeenCalled();
		expect(errors).toEqual([]);
	});

	it('a Feb-30 style value is no date: the helper returns null, not a rolled-over age', () => {
		mount(16);
		expect(window.verenigingen.utils.completedAgeYears('2026-02-30')).toBeNull();
		expect(window.verenigingen.utils.completedAgeYears('not-a-date')).toBeNull();
		expect(window.verenigingen.utils.completedAgeYears('')).toBeNull();
	});

	it('Feb 29 birthday counts as passed on 1 March, as the server does', () => {
		mount(16);
		const age = (now) => window.verenigingen.utils.completedAgeYears('2008-02-29', now);
		expect(age(new Date(2026, 1, 28))).toBe(17);
		expect(age(new Date(2026, 2, 1))).toBe(18);
	});

	it('west of UTC the birth date is the local day, in ANY runner zone (child process, TZ=America/New_York)', () => {
		// CI runs jest in UTC, where a UTC-parse regression is invisible; pin the zone in a child.
		const script = `
			global.window = global;
			global.frappe = { provide(p) { let o = global; p.split('.').forEach((k) => { o[k] = o[k] || {}; o = o[k]; }); } };
			require(${JSON.stringify(HELPERS_PATH)});
			const f = global.verenigingen.utils.completedAgeYears;
			const day = (m, d) => new Date(2026, m, d, 12, 0);
			console.log(JSON.stringify([f('2010-06-15', day(5, 14)), f('2010-06-15', day(5, 15)), f('2010-06-15', day(5, 16))]));
		`;
		const out = require('child_process').execFileSync(process.execPath, ['-e', script], {
			env: { ...process.env, TZ: 'America/New_York' },
			encoding: 'utf8'
		});
		// birthday tomorrow -> 15, today -> 16, yesterday -> 16. A UTC parse gives 16 on the first.
		expect(JSON.parse(out)).toEqual([15, 16, 16]);
	});
});
