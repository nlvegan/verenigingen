/**
 * @fileoverview #4901: the page asked for the export with frappe.call, which only reads JSON, so the
 * browser never got the file. This drives the REAL page class.
 */
const fs = require('fs');
const path = require('path');

const PAGE = path.join(__dirname, '../../verenigingen/page/membership_analytics/membership_analytics');
const ENDPOINT =
	'/api/method/verenigingen.verenigingen.page.membership_analytics.membership_analytics.export_dashboard_data';

function loadPageClass(frappe, $) {
	const source = fs.readFileSync(`${PAGE}.js`, 'utf8');
	// The page script is plain browser JS that Frappe evaluates, so evaluating it drives the real code.
	// eslint-disable-next-line no-new-func
	return new Function('frappe', '$', '__', `${source}\nreturn MembershipAnalytics;`)(frappe, $, (text) => text);
}

describe('Membership Analytics export (#4901)', () => {
	let frappe;
	let page;
	let clicks;

	beforeEach(() => {
		frappe = { pages: { 'membership-analytics': {} }, call: jest.fn(), dom: { freeze: jest.fn() } };
		window.open_url_post = jest.fn();
		clicks = {};
		// Records the click handlers: $(document).on('click', selector, handler).
		const $ = () => ({ on: (_event, selector, handler) => (clicks[selector] = handler) });
		page = new (loadPageClass(frappe, $))({});
	});

	afterEach(() => {
		delete window.open_url_post;
	});

	test.each(['excel', 'csv'])('%s is posted as a form with the choices of the page', (format) => {
		Object.assign(page.filters, {
			year: '2025',
			period: 'quarter',
			cohort_interval: 'yearly',
			chapter: 'Utrecht'
		});

		page.export_data(format);

		expect(frappe.call).not.toHaveBeenCalled();
		expect(window.open_url_post).toHaveBeenCalledTimes(1);
		const [url, args, newWindow] = window.open_url_post.mock.calls[0];
		expect(url).toBe(ENDPOINT);
		expect(args).toMatchObject({ year: '2025', period: 'quarter', cohort_interval: 'yearly', format });
		expect(args.filters.chapter).toBe('Utrecht');
		expect(newWindow).toBe(true);
	});

	test.each(['excel', 'csv'])('the button %s exports that format', (format) => {
		page.setup_buttons();
		clicks[`#btn-export-${format}`]({ preventDefault: jest.fn() });
		expect(window.open_url_post.mock.calls[0][1].format).toBe(format);
	});

	test('the menu offers Excel and CSV, not PDF', () => {
		const html = fs.readFileSync(`${PAGE}.html`, 'utf8');
		const choices = [...html.matchAll(/id="btn-export-(\w+)"/g)].map((match) => match[1]);
		expect(choices).toEqual(['excel', 'csv']);
	});
});
