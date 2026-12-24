/* eslint-env jest */
/**
 * @fileoverview "Send Overdue Reminders" on the Chapter Expense Report tells what the server did (#4804)
 *
 * The button said "Overdue reminders sent" whatever came back, also when nobody was mailed.
 */
const escape_html = (text) => String(text).replace(/</g, '&lt;').replace(/>/g, '&gt;');

const REPORT = '../../verenigingen/report/chapter_expense_report/chapter_expense_report.js';

function clickReminderButton(message) {
	const alerts = [];
	const buttons = {};
	global.__ = (text) => text;
	global.frappe = {
		query_reports: {},
		datetime: { add_months: () => '', get_today: () => '' },
		utils: { escape_html },
		show_alert: (alert, seconds) => alerts.push({ ...alert, seconds }),
		call: ({ callback }) => callback({ message })
	};
	jest.isolateModules(() => require(REPORT));
	frappe.query_reports['Chapter Expense Report'].onload({
		page: { add_inner_button: (label, action) => (buttons[label] = action) }
	});
	buttons['Send Overdue Reminders']();
	return alerts;
}

describe('Send Overdue Reminders', () => {
	it('shows the message of the server when everybody was mailed', () => {
		const [alert] = clickReminderButton({ success: true, not_notified: [], message: 'Sent 2 reminder(s)' });
		expect(alert).toMatchObject({ message: 'Sent 2 reminder(s)', indicator: 'green' });
	});

	it('warns, with the text escaped, when somebody was not mailed', () => {
		const [alert] = clickReminderButton({
			success: false,
			not_notified: [{ approver: '<b>x</b>', reason: 'r' }],
			message: 'Sent 0 reminder(s). Not mailed: <b>x</b> (r)'
		});
		expect(alert.indicator).toBe('orange');
		expect(alert.message).toBe('Sent 0 reminder(s). Not mailed: &lt;b&gt;x&lt;/b&gt; (r)');
	});
});
