/* eslint-disable no-new-func -- the shipped report script is plain browser JS; evaluating it is the only way to drive the real code. */
/**
 * @fileoverview The repair button of "Members Without Dues Schedule" must show WHY it made no schedule
 * (#4975): it showed only how many members failed.
 */

const fs = require('fs');
const path = require('path');

const REPORT = path.join(
	__dirname,
	'../../verenigingen/report/members_without_dues_schedule/members_without_dues_schedule.js'
);

/** Press the button with this answer of the server; returns the message that staff see. */
function press(results) {
	const shown = [];
	const frappe = {
		query_reports: {},
		utils: { escape_html: (text) => String(text).replace(/&/g, '&amp;').replace(/</g, '&lt;') },
		msgprint: (message) => shown.push(message),
		confirm: (text, yes) => yes(),
		datetime: { get_today: () => '2026-12-26' },
		call: (options) =>
			options.callback({
				message: { success: true, total_processed: results.length, success_count: 0, skipped_count: 0, results }
			})
	};
	const translate = (text) => text;
	// As strip_html of the framework: what stands between < and > is left out.
	const stripHtml = (text) =>
		String(text)
			.split('<')
			.map((part, i) => (i ? part.slice(part.indexOf('>') + 1) : part))
			.join('');
	new Function('frappe', '__', 'strip_html', fs.readFileSync(REPORT, 'utf8'))(frappe, translate, stripHtml);
	let click;
	Object.values(frappe.query_reports)[0].onload({
		page: { add_inner_button: (label, handler) => (click = handler) },
		data: [{ member_id: 'M-1', days_overdue: 0, dues_schedule_status: 'No Schedule' }],
		refresh: () => {}
	});
	click();
	document.body.innerHTML = shown[0].message;
	return document.body;
}

describe('repair button: members that got no schedule (#4975)', () => {
	test('names the member and the reason', () => {
		const body = press([{ member: 'M-1', success: false, message: 'Fill in the Dues Rate' }]);
		expect([...body.querySelectorAll('li')].map((li) => li.textContent)).toEqual(['M-1: Fill in the Dues Rate']);
	});

	test('a link of the framework is shown as text, other markup is not run', () => {
		const body = press([
			{ member: 'M-1<img src=x>', success: false, message: 'has <a href="/x">Schedule-1</a> & more' }
		]);
		expect(body.querySelectorAll('li a, li img')).toHaveLength(0);
		expect(body.querySelector('li').textContent).toBe('M-1<img src=x>: has Schedule-1 & more');
	});

	test('no list for members that were repaired or skipped', () => {
		const body = press([
			{ member: 'M-1', success: true, message: 'made' },
			{ member: 'M-2', success: false, skipped: true, message: 'Lifetime' }
		]);
		expect([...body.querySelectorAll('li')].map((li) => li.textContent)).toEqual(['Lifetime']);
	});
});
