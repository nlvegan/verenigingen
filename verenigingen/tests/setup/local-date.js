/**
 * Local-calendar date helpers for Jest tests (#4272, class of #4244).
 *
 * Frappe sends and expects dates as "YYYY-MM-DD" strings for the user's LOCAL day.
 * `date.toISOString().split('T')[0]` is the UTC day, which differs from the local day for
 * an hour or more every day on any non-UTC box (00:00-01:00 in Amsterdam, the evening in
 * New York), so a test that builds "tomorrow" from the local clock and formats it that way
 * is wrong for part of every day. Build the string from the local date parts instead.
 */
const pad = (n) => String(n).padStart(2, '0');

/** "YYYY-MM-DD" of a Date's local calendar day. */
function localYmd(date) {
	return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/** The local "YYYY-MM-DD" `days` calendar days from today (negative = past). */
function localYmdOffset(days) {
	const d = new Date();
	d.setDate(d.getDate() + days);
	return localYmd(d);
}

/**
 * Date for a date input: a bare "YYYY-MM-DD" is a local calendar day (new Date() would read
 * it as UTC midnight, which is the previous local day west of UTC); anything else goes to
 * the Date constructor unchanged.
 */
function toLocalDate(input) {
	const m = typeof input === 'string' && /^(\d{4})-(\d{2})-(\d{2})$/.exec(input);
	return m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : new Date(input);
}

module.exports = { localYmd, localYmdOffset, toLocalDate };
