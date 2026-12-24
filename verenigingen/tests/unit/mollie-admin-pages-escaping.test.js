/**
 * @fileoverview Mollie admin pages: server / CSV values must be escaped where they
 * enter innerHTML or a msgprint message (issue #3596).
 *
 * The pages keep their JavaScript in an inline <script> block of a .html template, so
 * the shipped template is read here, its <script> text is extracted, Jinja
 * expressions are blanked, and the script is evaluated in jsdom with only the
 * framework edge stubbed (frappe.*). document.getElementById lazily creates real
 * elements, so the real innerHTML parser runs. The property asserted is on the
 * PARSED DOM: no element or event-handler attribute came out of the payload, and the
 * text reads back as the value the server sent.
 */

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = path.join(__dirname, '../..');

// The recreation page reads its date-only values through verenigingen.utils.parseLocalDate (#4513);
// the real page has the helper from web_include_js, so load the real helper and hand it to the
// compiled script (which runs in the outer context, not on jest's global).
global.frappe = global.frappe || {};
global.frappe.provide =
	global.frappe.provide ||
	function provide(p) {
		let obj = global;
		for (const part of p.split('.')) {
			obj[part] = obj[part] || {};
			obj = obj[part];
		}
		return obj;
	};
require('../../public/js/utils/operation-result-helpers.js');

const DASHBOARD = 'www/mollie_dashboard.html';
const DUES = 'templates/pages/includes/mollie_dues_payment_processor.html';
const RECREATION = 'templates/pages/mollie_subscription_recreation.html';
const BULK = 'templates/pages/mollie_bulk_payment_creation.html';

const IMG = '<img src=x onerror=alert(1)>';
const SVG = '<svg onload=alert(2)>';
const BREAKOUT = '"><img src=x onerror=alert(4)>';

const ESCAPE_MAP = {
	'&': '&amp;',
	'<': '&lt;',
	'>': '&gt;',
	'"': '&quot;',
	"'": '&#39;',
	'`': '&#x60;',
	'=': '&#x3D;'
};

function scriptOf(template) {
	const html = fs.readFileSync(path.join(ROOT, template), 'utf8');
	const blocks = [...html.matchAll(/<script>([\s\S]*?)<\/script\s*>/gi)].map((m) => m[1]);
	expect(blocks).toHaveLength(1);
	return blocks[0].replace(/\{\{[\s\S]*?\}\}/g, "''");
}

function load(template, exportNames, frappeOverrides = {}) {
	document.body.innerHTML = '';
	const msgprints = [];
	const frappe = {
		ready: () => {},
		utils: { escape_html: (t) => (t == null ? '' : String(t).replace(/[&<>"'`=]/g, (c) => ESCAPE_MAP[c])) },
		msgprint: (o) => msgprints.push(o),
		confirm: () => {},
		show_alert: () => {},
		show_progress: () => {},
		hide_progress: () => {},
		call: async () => ({ message: {} }),
		...frappeOverrides
	};
	document.getElementById = (id) => {
		let el = document.body.querySelector(`[id="${id}"]`);
		if (!el) {
			el = document.createElement(/table/.test(id) ? 'tbody' : 'div');
			el.scrollIntoView = () => {};
			el.id = id;
			document.body.appendChild(el);
		}
		return el;
	};
	const src = `${scriptOf(template)}\nreturn { ${exportNames.join(', ')} };`;
	const fns = vm.compileFunction(src, [
		'frappe',
		'__',
		'document',
		'FileReader',
		'verenigingen',
		'setTimeout',
		'setInterval'
	])(
		frappe,
		(str, args) => str.replace(/\{(\d+)\}/g, (m, i) => (args ? args[i] : m)),
		document,
		FileReader,
		global.verenigingen,
		setTimeout,
		setInterval
	);
	return { fns, msgprints };
}

function expectNoInjection(root) {
	expect(root.querySelector('img, svg, script, [onerror], [onload]')).toBeNull();
}

function parse(html) {
	const box = document.createElement('div');
	box.innerHTML = html;
	return box;
}

describe('mollie_dashboard.html (#3596)', () => {
	test('settlement reference, status and date are text, not markup', () => {
		const { fns } = load(DASHBOARD, ['displayDashboard']);
		fns.displayDashboard({
			balances: { available: 1, pending: 2 },
			recent_settlements: [
				{ settled_at: '<b>when</b>', reference: IMG, amount: '5', status: SVG },
				{ date: '<i>d</i>', reference: 'r', amount: '1', status: 'paidout' }
			]
		});
		const table = document.getElementById('settlements-table');
		expectNoInjection(table);
		expect(table.querySelector('b, i')).toBeNull();
		const cells = [...table.querySelectorAll('td')].map((td) => td.textContent);
		expect(cells.slice(0, 2)).toEqual(['<b>when</b>', IMG]);
		expect(cells[3]).toBe(SVG);
	});

	test('next settlement status is text, not markup', () => {
		const { fns } = load(DASHBOARD, ['displayDashboard']);
		fns.displayDashboard({
			balances: { available: 1, pending: 2 },
			settlement_metrics: { next_settlement: { status: IMG } }
		});
		const el = document.getElementById('next-payout-status');
		expectNoInjection(el);
		expect(el.textContent).toBe(`Settlement ${IMG}`);
	});
});

describe('mollie_dashboard.html: a part that could not be fetched (#4797)', () => {
	const COMPLETE = {
		balances: { available: 100, pending: 7 },
		revenue_metrics: { this_week: 1, this_month: 2, this_quarter: 3 },
		recent_settlements: [{ date: '2026-12-01', reference: 'ref', amount: '5', status: 'paidout' }],
		settlement_metrics: { next_settlement: null, open_settlement: null },
		reconciliation_status: { percentage: 50, reconciled: 1, total: 2 },
		errors: {}
	};
	const text = (id) => document.getElementById(id).textContent;
	const show = (...answers) => {
		const { fns } = load(DASHBOARD, ['displayDashboard']);
		answers.forEach((data) => fns.displayDashboard(data));
	};

	test('nothing that is missing is shown as an amount, and each reason is text', () => {
		show(COMPLETE, {
			balances: { available: null, pending: null },
			revenue_metrics: { this_week: null, this_month: null, this_quarter: null },
			recent_settlements: null,
			settlement_metrics: { next_settlement: null, open_settlement: null },
			reconciliation_status: { percentage: null, reconciled: null, total: null },
			errors: {
				balances: IMG,
				revenue_metrics: SVG,
				recent_settlements: 'e3',
				next_settlement: 'e4',
				reconciliation_status: 'e5'
			}
		});
		for (const id of [
			'current-balance',
			'pending-balance',
			'week-revenue',
			'month-revenue',
			'quarter-revenue',
			'settlements-table',
			'reconciliation-progress',
			'next-payout-amount',
			'next-payout-status'
		]) {
			expect([id, text(id)]).toEqual([id, 'Not available']);
		}
		expect(text('reconciled-count') + text('total-count')).toBe('??');
		const bar = document.getElementById('reconciliation-progress');
		expect([bar.style.width, bar.classList.contains('bg-secondary')]).toEqual(['100%', true]);
		expect(text('next-payout-date')).toBe('-');
		const box = document.getElementById('dashboard-incomplete');
		expect(box.style.display).toBe('block');
		expectNoInjection(box);
		expect([...box.querySelectorAll('li')].map((li) => li.textContent)).toEqual([
			`Balance: ${IMG}`,
			`Revenue: ${SVG}`,
			'Recent settlements: e3',
			'Next payout: e4',
			'Payment success rate: e5'
		]);
	});

	test('a reason that several parts share is given once', () => {
		show({ ...COMPLETE, errors: { revenue_metrics: 'down', balances: 'other', reconciliation_status: 'down' } });
		const items = document.querySelectorAll('#dashboard-incomplete li');
		expect([...items].map((li) => li.textContent)).toEqual([
			'Balance: other',
			'Revenue, Payment success rate: down'
		]);
	});

	test('a part this page does not show gives no notice', () => {
		show({ ...COMPLETE, errors: { open_settlement: 'down' } });
		expect(document.getElementById('dashboard-incomplete').style.display).toBe('none');
		expect(text('next-payout-status')).toBe('Accumulating');
	});

	test('without the balance there is no expected amount and no "No balance"', () => {
		show({ ...COMPLETE, balances: { available: null, pending: null }, errors: { balances: 'down' } });
		expect(text('next-payout-amount')).toBe('Not available');
		expect(text('next-payout-status')).toBe('Not available');
		expect(text('week-revenue')).toBe('€1.00');
	});

	test('control: a complete answer has no notice, also after an incomplete one, and zero stays zero', () => {
		const noRate = { percentage: null, reconciled: null, total: null };
		show({ ...COMPLETE, reconciliation_status: noRate, errors: { balances: 'down' } }, COMPLETE);
		const bar = document.getElementById('reconciliation-progress');
		expect([bar.style.width, bar.classList.contains('bg-secondary')]).toEqual(['50%', false]);
		expect(document.getElementById('dashboard-incomplete').style.display).toBe('none');
		expect(text('next-payout-amount')).toBe('€107.00');
		expect(text('reconciliation-progress')).toBe('50%');

		show({ ...COMPLETE, balances: { available: 0, pending: 0 }, recent_settlements: [] });
		expect(text('current-balance')).toBe('€0.00');
		expect(text('next-payout-status')).toBe('No balance');
		expect(text('settlements-table')).toBe('No recent settlements');
	});
});

describe('mollie_dashboard.html: an outage and the next load (#4824)', () => {
	const PAUSE = 30000;
	const DATA = {
		balances: { available: 1, pending: 2 },
		recent_settlements: [],
		settlement_metrics: {},
		errors: {}
	};
	const display = (id) => document.getElementById(id).style.display;
	const text = (id) => document.getElementById(id).textContent;

	beforeEach(() => jest.useFakeTimers());
	afterEach(() => jest.useRealTimers());

	// The order of frappe's website.js: `always` first; then `callback` for a 200 and `error` for a
	// 417 only. A 500, a 502 or a lost connection calls neither of the two.
	function answer(options, status, body) {
		if (options.always) options.always(body);
		if (status === 200 && options.callback) options.callback(body);
		if (status === 417 && options.error) options.error(body);
	}

	function open() {
		const calls = [];
		load(DASHBOARD, ['loadDashboard'], { ready: (start) => start(), call: (options) => calls.push(options) });
		expect(calls).toHaveLength(1);
		return calls;
	}

	test('no second load is started while the first has not ended', () => {
		const calls = open();
		jest.advanceTimersByTime(20 * 60 * 1000);
		expect(calls).toHaveLength(1);
	});

	const ENDINGS = {
		'an answer': [200, { message: { success: true, data: DATA } }],
		'an answer that cannot be shown': [200, { message: { success: true, data: { errors: {} } } }],
		'a refusal by the endpoint': [200, { message: { success: false, error: 'not configured' } }],
		'an empty answer': [200, {}],
		'an exception': [417, { exc_type: 'ValidationError' }],
		'no permission': [403, {}],
		'a server error': [500, { exc_type: 'QueryDeadlockError' }],
		'a request that the web server cut off': [502, {}],
		'a lost connection': [0, { readyState: 0, status: 0 }]
	};

	test.each(Object.entries(ENDINGS))('after %s one next load follows, 30 seconds later', (name, [status, body]) => {
		const calls = open();
		jest.advanceTimersByTime(5 * 60 * 1000);
		try {
			answer(calls[0], status, body);
		} catch (e) {
			expect(name).toBe('an answer that cannot be shown');
		}
		jest.advanceTimersByTime(PAUSE - 1);
		expect(calls).toHaveLength(1);
		jest.advanceTimersByTime(1);
		expect(calls).toHaveLength(2);
		jest.advanceTimersByTime(20 * PAUSE);
		expect(calls).toHaveLength(2);
	});

	test.each([417, 403, 500, 502, 0])('a load that ended with status %i is shown as an error', (status) => {
		const calls = open();
		answer(calls[0], status, {});
		expect([display('dashboard-error'), display('dashboard-content')]).toEqual(['block', 'none']);
		expect(display('dashboard-loading')).toBe('none');
		expect(text('error-message')).toMatch(/^Failed to load dashboard/);
		expect(text('error-message')).not.toContain('undefined');

		jest.advanceTimersByTime(PAUSE);
		answer(calls[1], 200, { message: { success: true, data: DATA } });
		expect([display('dashboard-error'), display('dashboard-content')]).toEqual(['none', 'block']);
	});

	test('the reason of a refusal by the endpoint is shown', () => {
		answer(open()[0], 200, { message: { success: false, error: 'not configured' } });
		expect(text('error-message')).toBe('not configured');
	});

	test('an outage is called an outage, another failure is not', () => {
		const { fns } = load(DASHBOARD, ['displayDashboard']);
		const heading = () => document.querySelector('#dashboard-incomplete strong').textContent;
		fns.displayDashboard({ ...DATA, errors: { balances: 'timed out' }, mollie_unreachable: true });
		expect(heading()).toBe('Mollie could not be reached.');
		expect(display('dashboard-incomplete')).toBe('block');
		fns.displayDashboard({ ...DATA, errors: { balances: '500' }, mollie_unreachable: false });
		expect(heading()).toBe('Not everything could be fetched from Mollie.');
	});
});

describe('mollie_dues_payment_processor.html (#3596)', () => {
	test('payments table: id attribute and processed-record name are inert', () => {
		const { fns } = load(DUES, ['renderPaymentsTable']);
		fns.renderPaymentsTable([
			{
				id: BREAKOUT,
				status: 'paid',
				amount: '1',
				payment_type: 'dues',
				processable: true,
				already_processed: false
			},
			{
				id: 'tr_2',
				status: 'paid',
				amount: '1',
				payment_type: 'dues',
				already_processed: true,
				payment_entry: IMG
			}
		]);
		const tbody = document.getElementById('dues-payments-table-body');
		expectNoInjection(tbody);
		expect(tbody.querySelector('.payment-checkbox').dataset.paymentId).toBe(BREAKOUT);
		expect(tbody.textContent).toContain(`${IMG} (PE)`);
	});

	test('processing results: every row field and the counters are inert', () => {
		const { fns } = load(DUES, ['displayProcessingResults']);
		fns.displayProcessingResults({
			total_requested: IMG,
			processed: SVG,
			skipped: 0,
			errors: 0,
			results: [
				{
					payment_id: IMG,
					status: SVG,
					member: '<u>m</u>',
					bank_transaction: '<b>bt</b>',
					error: '<s>err</s>'
				},
				{ payment_id: 'tr', status: 'success', payment_entry: IMG, skipped_reason: IMG }
			]
		});
		const box = document.getElementById('dues-processing-results');
		expectNoInjection(box);
		expect(box.querySelector('u, b, s')).toBeNull();
		const cells = [...box.querySelectorAll('tbody td')].map((td) => td.textContent);
		expect(cells.slice(0, 5)).toEqual([IMG, SVG, '<u>m</u>', '<b>bt</b> (BT)', '<s>err</s>']);
	});

	test('a server error reaches msgprint escaped', async () => {
		const { fns, msgprints } = load(DUES, ['retrieveCustomerPayments'], {
			call: async () => ({ message: { error: IMG } })
		});
		document.getElementById('dues-customer-id').value = 'x';
		document.getElementById('dues-customer-id').outerHTML = '<input id="dues-customer-id" value="cst_1">';
		await fns.retrieveCustomerPayments();
		expectNoInjection(parse(msgprints[0].message));
		expect(parse(msgprints[0].message).textContent).toBe(IMG);
	});
});

describe('mollie_subscription_recreation.html (#3596)', () => {
	test('validation table: ids, status, mandate and dates are inert', () => {
		const { fns } = load(RECREATION, ['displayValidationResults']);
		fns.displayValidationResults({
			total_rows: IMG,
			results: [
				{
					customer_id: IMG,
					subscription_id: SVG,
					status: BREAKOUT,
					mandate_valid: false,
					mandate_status: BREAKOUT,
					current_mandate_id: BREAKOUT,
					current_interval: '<b>1 month</b>',
					current_next_invoice_date: '<i>d</i>',
					planned_next_invoice_date: IMG,
					warnings: ['<u>w</u>']
				}
			]
		});
		const card = document.getElementById('validation_table_body');
		expectNoInjection(card);
		expectNoInjection(document.getElementById('validation_summary'));
		expect(card.querySelector('b, i, u')).toBeNull();
		const cells = [...card.querySelectorAll('td')].map((td) => td.textContent);
		expect(cells[1]).toBe(IMG);
		expect(cells[2]).toBe(SVG);
	});

	test('recreation results: ids, status, interval and summary are inert', () => {
		const { fns } = load(RECREATION, ['displayRecreationResults']);
		fns.displayRecreationResults({
			summary: { total: IMG, success: 0, errors: SVG },
			results: [
				{
					status: BREAKOUT,
					customer_id: IMG,
					old_subscription_id: SVG,
					new_subscription_id: '<b>n</b>',
					interval: '<i>i</i>',
					next_invoice_date: '<u>d</u>',
					error: '<s>e</s>'
				}
			]
		});
		const tbody = document.getElementById('recreation_table_body');
		expectNoInjection(tbody);
		expectNoInjection(document.getElementById('recreation_summary'));
		expect(tbody.querySelector('b, i, u, s')).toBeNull();
		const cells = [...tbody.querySelectorAll('td')].map((td) => td.textContent);
		expect(cells.slice(1, 5)).toEqual([IMG, SVG, '<b>n</b>', '<i>i</i>']);
	});

	test('a recreation error reaches msgprint escaped', async () => {
		const { fns, msgprints } = load(RECREATION, ['executeRecreation'], {
			call: async () => ({ message: { status: 'error', error: IMG } })
		});
		await fns.executeRecreation([]);
		expectNoInjection(parse(msgprints[0].message));
		expect(parse(msgprints[0].message).textContent).toBe(IMG);
	});
});

describe('mollie_bulk_payment_creation.html (#3596)', () => {
	test('payment results: member name, ids, status and counters are inert', () => {
		const { fns } = load(BULK, ['displayPaymentResults']);
		fns.displayPaymentResults({
			summary: { total: IMG, success: SVG, errors: IMG, skipped: SVG, total_amount: 1 },
			results: [
				{
					status: BREAKOUT,
					customer_id: IMG,
					member_name: SVG,
					payment_id: '<b>tr</b>',
					amount: '1',
					charge_date: '<i>d</i>',
					error: '<u>e</u>'
				}
			]
		});
		const tbody = document.getElementById('payment_table_body');
		expectNoInjection(tbody);
		expectNoInjection(document.getElementById('payment_summary'));
		expect(tbody.querySelector('b, i, u')).toBeNull();
		const cells = [...tbody.querySelectorAll('td')].map((td) => td.textContent);
		expect(cells.slice(0, 4)).toEqual([BREAKOUT, IMG, SVG, '<b>tr</b>']);
	});

	test('a creation error reaches msgprint escaped', async () => {
		const { fns, msgprints } = load(BULK, ['executePayments'], {
			call: async () => ({ message: { status: 'error', error: IMG } })
		});
		await fns.executePayments([]);
		expectNoInjection(parse(msgprints[0].message));
		expect(parse(msgprints[0].message).textContent).toBe(IMG);
	});
});

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
const rejecting = async () => {
	throw new Error(IMG);
};
const errorReply = async () => ({ message: { status: 'error', error: IMG, ok: false } });

function expectMsgInert(msgprints) {
	expect(msgprints.length).toBeGreaterThan(0);
	const box = parse(msgprints[msgprints.length - 1].message);
	expectNoInjection(box);
	expect(box.textContent).toContain(IMG);
}

async function click(id) {
	document.getElementById(id).dispatchEvent(new Event('click'));
	await flush();
	await flush();
}

describe('remaining sinks (#3596 round 2)', () => {
	test('dashboard: settlement amount is inert', () => {
		const { fns } = load(DASHBOARD, ['displayDashboard']);
		fns.displayDashboard({
			balances: { available: 1, pending: 2 },
			recent_settlements: [{ settled_at: 'd', reference: 'r', amount: IMG, status: 'paidout' }]
		});
		const table = document.getElementById('settlements-table');
		expectNoInjection(table);
		expect(table.textContent).toContain(IMG);
	});

	test('dues: retrieve catch path msgprint is inert', async () => {
		const { fns, msgprints } = load(DUES, ['retrieveCustomerPayments'], { call: rejecting });
		document.getElementById('dues-customer-id').outerHTML = '<input id="dues-customer-id" value="cst_1">';
		await fns.retrieveCustomerPayments();
		expectMsgInert(msgprints);
	});

	function duesWithSelection(call) {
		const loaded = load(DUES, ['renderPaymentsTable', 'processSelectedPayments'], {
			call,
			confirm: (m, yes) => yes()
		});
		document.getElementById('dues-customer-id').outerHTML = '<input id="dues-customer-id" value="cst_1">';
		loaded.fns.renderPaymentsTable([
			{
				id: 'tr_1',
				status: 'paid',
				amount: '1',
				payment_type: 'dues',
				processable: true,
				already_processed: false
			}
		]);
		document.querySelector('.payment-checkbox').checked = true;
		return loaded;
	}

	test('dues: process error reply msgprint is inert', async () => {
		const { fns, msgprints } = duesWithSelection(async () => ({ message: { error: IMG } }));
		await fns.processSelectedPayments();
		expectMsgInert(msgprints);
	});

	test('dues: process catch path msgprint is inert', async () => {
		const { fns, msgprints } = duesWithSelection(rejecting);
		await fns.processSelectedPayments();
		expectMsgInert(msgprints);
	});

	test('dues: skipped and errors counters are inert', () => {
		const { fns } = load(DUES, ['displayProcessingResults']);
		fns.displayProcessingResults({ total_requested: 1, processed: 1, skipped: IMG, errors: SVG });
		const box = document.getElementById('dues-processing-results');
		expectNoInjection(box);
		expect(box.textContent).toContain(IMG);
		expect(box.textContent).toContain(SVG);
	});

	test('recreation: export error reply and catch path msgprints are inert', async () => {
		for (const call of [errorReply, rejecting]) {
			const { fns, msgprints } = load(RECREATION, ['setExport(v){exportCsvContent=v}'], { call });
			fns.setExport('customer_id\ncst_1');
			await click('export_btn');
			expectMsgInert(msgprints);
		}
	});

	test('recreation: export summary counts are inert', async () => {
		const { fns } = load(RECREATION, ['setExport(v){exportCsvContent=v}'], {
			call: async () => ({ message: { subscription_count: IMG, customer_count: SVG, csv_content: 'x' } })
		});
		fns.setExport('customer_id\ncst_1');
		await click('export_btn');
		const box = document.getElementById('export_summary');
		expectNoInjection(box);
		expect(box.textContent).toContain(IMG);
	});

	test('recreation: validate error reply and catch path msgprints are inert', async () => {
		for (const call of [errorReply, rejecting]) {
			const { fns, msgprints } = load(RECREATION, ['setCsv(v){csvContent=v}'], { call });
			document.getElementById('description_suffix').outerHTML = '<input id="description_suffix" value="">';
			fns.setCsv('customer_id\ncst_1');
			await click('validate_btn');
			expectMsgInert(msgprints);
		}
	});

	test('recreation: recreate catch path msgprint is inert', async () => {
		const { fns, msgprints } = load(RECREATION, ['executeRecreation'], { call: rejecting });
		await fns.executeRecreation([]);
		expectMsgInert(msgprints);
	});

	test('recreation: result summary success counter and error details are inert', () => {
		const { fns } = load(RECREATION, ['displayRecreationResults']);
		fns.displayRecreationResults({
			summary: { total: 1, success: IMG, errors: 0 },
			results: [{ status: 'error', customer_id: 'c', old_subscription_id: 's', error: IMG, details: SVG }]
		});
		expectNoInjection(document.getElementById('recreation_summary'));
		expect(document.getElementById('recreation_summary').textContent).toContain(IMG);
		const tbody = document.getElementById('recreation_table_body');
		expectNoInjection(tbody);
		expect(tbody.textContent).toContain(IMG);
		expect(tbody.textContent).toContain(SVG);
	});

	test('recreation: a status with a space cannot add CSS classes', () => {
		const { fns } = load(RECREATION, ['displayValidationResults', 'displayRecreationResults']);
		fns.displayValidationResults({ total_rows: 1, results: [{ status: 'valid evil-class', customer_id: 'c' }] });
		fns.displayRecreationResults({
			summary: { total: 1, success: 0, errors: 1 },
			results: [{ status: 'error evil-class', customer_id: 'c', old_subscription_id: 's' }]
		});
		expect(document.querySelector('.evil-class')).toBeNull();
		const badges = [...document.querySelectorAll('.status-badge')];
		expect(badges).toHaveLength(2);
		badges.forEach((b) => expect([...b.classList].sort()).toEqual(['status-badge', 'status-error']));
	});

	test('recreation: known statuses keep their CSS class', () => {
		const { fns } = load(RECREATION, ['displayValidationResults']);
		fns.displayValidationResults({
			total_rows: 3,
			results: [
				{ status: 'valid', customer_id: 'a' },
				{ status: 'warning', customer_id: 'b' },
				{ status: 'error', customer_id: 'c' }
			]
		});
		const classes = [...document.querySelectorAll('.status-badge')].map((b) => b.classList[1]);
		expect(classes).toEqual(['status-valid', 'status-warning', 'status-error']);
	});

	test('bulk: validate error reply and catch path msgprints are inert', async () => {
		for (const call of [errorReply, rejecting]) {
			const { fns, msgprints } = load(BULK, ['setCsv(v){csvContent=v}'], { call });
			fns.setCsv('customer_id\ncst_1');
			await click('validate_btn');
			expectMsgInert(msgprints);
		}
	});

	test('bulk: create catch path msgprint is inert', async () => {
		const { fns, msgprints } = load(BULK, ['executePayments'], { call: rejecting });
		await fns.executePayments([]);
		expectMsgInert(msgprints);
	});
});

describe('control: the extractor really sees the shipped scripts', () => {
	test('a benign value renders as itself', () => {
		const { fns } = load(BULK, ['displayPaymentResults']);
		fns.displayPaymentResults({
			summary: { total: 1, success: 1, errors: 0, skipped: 0, total_amount: 1 },
			results: [{ status: 'success', customer_id: 'cst_1', member_name: 'Jan', payment_id: 'tr_1', amount: '1' }]
		});
		const cells = [...document.getElementById('payment_table_body').querySelectorAll('td')].map(
			(td) => td.textContent
		);
		expect(cells.slice(0, 4)).toEqual(['success', 'cst_1', 'Jan', 'tr_1']);
	});
});
