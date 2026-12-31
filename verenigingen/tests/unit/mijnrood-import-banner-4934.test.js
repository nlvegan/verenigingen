/* eslint-env jest */
/**
 * @fileoverview The banner of a completed MijnRood CSV import does not contradict its result (#4934)
 *
 * It said "Import completed successfully!" in green, also when members need attention.
 */
const CONTROLLER = '../../verenigingen/doctype/mijnrood_csv_import/mijnrood_csv_import.js';

function banner(handler, doc) {
	const handlers = [];
	const intros = [];
	global.__ = (text) => text;
	global.frappe = {
		ui: { form: { on: (doctype, events) => handlers.push(events) } }
	};
	jest.isolateModules(() => require(CONTROLLER));
	const events = handlers.find((entry) => entry[handler]);
	events[handler]({
		doc: { docstatus: 1, csv_file: '/private/files/members.csv', import_status: 'Completed', ...doc },
		add_custom_button: () => {},
		set_intro: (message, colour) => intros.push([message, colour])
	});
	return intros[intros.length - 1];
}

describe.each(['refresh', 'import_status'])('the banner of a completed import, on %s', (handler) => {
	it('is green when the Error Log is empty', () => {
		expect(banner(handler, { error_log: '' })).toEqual(['Import completed. See the summary.', 'green']);
	});

	it('warns when the Error Log says something', () => {
		const log = '=== 1 row(s) not imported ===\nLidnr 1: not known';
		expect(banner(handler, { error_log: log })).toEqual(['Import completed. See the summary.', 'orange']);
	});
});
