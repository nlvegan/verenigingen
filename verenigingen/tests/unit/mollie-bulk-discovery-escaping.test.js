/**
 * @fileoverview Mollie bulk payment discovery page: server values must be escaped
 * where they enter .html() (issue #3587).
 *
 * The page file registers a frappe page at load and keeps render_results /
 * render_bulk_results module-private, so the shipped source is evaluated with the
 * framework edge stubbed: `$` records what each sink received (a real jQuery is not
 * needed), msgprint records its message, and frappe.utils.escape_html is a verbatim
 * copy of Frappe's. The recorded HTML is PARSED by jsdom, never substring-matched:
 * the property is "no element came out of the payload and the text reads back as the
 * value the server sent".
 */

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = fs.readFileSync(
	path.join(
		__dirname,
		'../../verenigingen_payments/page/mollie_bulk_payment_discovery/mollie_bulk_payment_discovery.js'
	),
	'utf8'
);

const IMG = '<img src=x onerror=alert(1)>';
const SVG = '<svg onload=alert(2)>';
const SCRIPT = '<script>alert(3)</script>';

const ESCAPE_MAP = {
	'&': '&amp;',
	'<': '&lt;',
	'>': '&gt;',
	'"': '&quot;',
	"'": '&#39;',
	'`': '&#x60;',
	'=': '&#x3D;'
};

// Does Frappe's request.js call the page's error handler? Not after a deadlock, a lock wait or an expired
// session: then it only shows its own dialog.
const FAILURES = {
	deadlock: false,
	'lock wait': false,
	'session expired': false,
	403: true,
	417: true,
	500: true,
	502: true,
	'no network': true
};

// frappe.call: the callback runs first, then the page is released and `always` runs. After a failure the
// page is released first, and only then Frappe looks who handles the error.
function answer(opts, sinks, frappeStub) {
	sinks.calls.push(opts.method.split('.').pop());
	if (opts.freeze) frappeStub.dom.freeze(opts.freeze_message);
	if (!sinks.failure) opts.callback({ message: sinks.response });
	if (opts.freeze) frappeStub.dom.unfreeze();
	if (opts.always) opts.always({});
	if (FAILURES[sinks.failure] && opts.error) opts.error();
}

function load() {
	const sinks = {
		html: {},
		msgprint: [],
		confirm: [],
		response: null,
		failure: null,
		calls: [],
		timers: [],
		freeze_count: 0,
		freeze_texts: []
	};
	// One recorder per selector so the summary and table sinks can be told apart.
	const recorders = {};
	const recorder = (sel) => {
		recorders[sel] = recorders[sel] || {
			html: (h) => {
				sinks.html[sel] = h;
				return recorders[sel];
			},
			show: () => recorders[sel],
			hide: () => recorders[sel],
			text: () => recorders[sel],
			find: () => ({ on: () => {} })
		};
		return recorders[sel];
	};
	const container = { find: recorder };
	// $(page.body).find('.mollie-discovery-container') -> container;
	// $(page.bulk_process_btn).find('span').text() / .show() / .hide() -> inert.
	const $stub = () => ({
		find: (sel) => (sel === '.mollie-discovery-container' ? container : recorder('btn')),
		hide: () => {},
		show: () => {},
		val: () => '',
		on: () => {}
	});
	const frappeStub = {
		pages: { 'mollie-bulk-payment-discovery': {} },
		utils: {
			escape_html: (t) => (t == null ? '' : String(t).replace(/[&<>"'`=]/g, (c) => ESCAPE_MAP[c] || c))
		},
		msgprint: (opts) => sinks.msgprint.push(opts),
		// The server answers with sinks.response or sinks.failure; the page's own handlers run for real.
		call: (opts) => answer(opts, sinks, frappeStub),
		dom: {
			// Frappe counts, and the text of the first freeze stays until the page is released
			freeze: (text) => {
				if (!sinks.freeze_count) sinks.freeze_texts.push(text);
				sinks.freeze_count += 1;
			},
			unfreeze: () => {
				sinks.freeze_count = Math.max(0, sinks.freeze_count - 1);
			}
		},
		confirm: (message, action) => {
			sinks.confirm.push(message);
			action();
		}
	};
	const fns = vm.compileFunction(
		`${SRC}\nreturn { render_results, render_bulk_results, run_discovery, process_single_payment, process_bulk_payments };`,
		['frappe', '$', '__', 'setTimeout']
	)(
		frappeStub,
		$stub,
		(s, args) => (args || []).reduce((out, v, i) => out.replace(`{${i}}`, v), s),
		(action) => sinks.timers.push(action)
	);
	return { fns, sinks };
}

function parse(html) {
	const box = document.createElement('div');
	box.innerHTML = html;
	return box;
}

function page() {
	return { body: {}, bulk_process_btn: {} };
}

function expectNoInjection(box) {
	expect(box.querySelector('img, svg, script, [onerror], [onload]')).toBeNull();
}

describe('render_results escapes server values (#3587)', () => {
	test('error_details member_full_name, error, step and member are text, not markup', () => {
		const { fns, sinks } = load();
		fns.render_results(
			page(),
			{
				retrieval_mode: 'customer',
				summary: SCRIPT,
				errors: 1,
				error_details: [
					{ member: 'MEM-1', member_full_name: IMG, error: SVG, step: '<b>step</b>' },
					{ payment_id: '<i>tr_1</i>', error: 'plain' }
				]
			},
			{}
		);
		const box = parse(sinks.html['.results-summary']);
		expectNoInjection(box);
		expect(box.querySelector('b, i')).toBeNull();
		const cells = [...box.querySelectorAll('tbody td')].map((td) => td.textContent);
		expect(cells[0]).toBe(`Member: MEM-1 (${IMG})`);
		expect(cells[1]).toBe('<b>step</b>');
		expect(cells[2]).toBe(SVG);
		expect(cells[3]).toBe('Payment: <i>tr_1</i>');
		expect(box.textContent).toContain(SCRIPT);
	});

	test('payments table cells are text, not markup', () => {
		const { fns, sinks } = load();
		fns.render_results(
			page(),
			{
				retrieval_mode: 'customer',
				summary: 's',
				customers: [
					{
						member: '<u>MEM</u>',
						member_full_name: IMG,
						payments: [
							{
								id: '"><img src=x onerror=alert(4)>',
								status: SVG,
								amount_display: '<b>1</b>',
								currency: 'EUR',
								payment_type: '<s>dues</s>',
								paid_at: '<q>x</q>',
								processable: true,
								already_processed: false
							},
							{
								id: 'tr_done',
								status: 'paid',
								amount_display: '2',
								already_processed: true,
								payment_entry: IMG,
								bank_transaction: SVG
							}
						]
					}
				],
				orphaned_transactions: [
					{ payment_id: 'tr_o', reason: IMG, status: 'paid', amount: '3', payment_type: 'x', paid_at: '' }
				]
			},
			{}
		);
		const box = parse(sinks.html['.results-table']);
		expectNoInjection(box);
		expect(box.querySelector('u, b, s, q')).toBeNull();
		expect(box.textContent).toContain(IMG);
		const btn = box.querySelector('button.process-payment');
		expect(btn.getAttribute('data-payment-id')).toBe('"><img src=x onerror=alert(4)>');
	});
});

describe('msgprint / confirm sinks escape server text (#3587)', () => {
	test('run_discovery failure (success:false) message is text', () => {
		const { fns, sinks } = load();
		sinks.response = { success: false, error: IMG };
		fns.run_discovery(page());
		const box = parse(sinks.msgprint[0].message);
		expectNoInjection(box);
		expect(box.textContent).toBe(IMG);
	});

	test('process_single_payment confirm and failure message are text', () => {
		const { fns, sinks } = load();
		sinks.response = { success: false, error: SVG };
		fns.process_single_payment(IMG, page());
		expectNoInjection(parse(sinks.confirm[0]));
		expect(parse(sinks.confirm[0]).textContent).toBe(`Process payment ${IMG}?`);
		const box = parse(sinks.msgprint[0].message);
		expectNoInjection(box);
		expect(box.textContent).toBe(SVG);
	});

	test('process_bulk_payments failure message is text', () => {
		const { fns, sinks } = load();
		sinks.response = { success: false, error: IMG };
		const p = page();
		p.processable_payment_ids = ['tr_1'];
		fns.process_bulk_payments(p);
		const box = parse(sinks.msgprint[0].message);
		expectNoInjection(box);
		expect(box.textContent).toBe(IMG);
	});

	test('plain text with an ampersand is escaped exactly once', () => {
		const { fns, sinks } = load();
		sinks.response = { success: false, error: "R&D can't" };
		fns.run_discovery(page());
		expect(sinks.msgprint[0].message).toBe('R&amp;D can&#39;t');
	});
});

describe('render_bulk_results escapes server values (#3587)', () => {
	test('detail payment_id and error are text, not markup', () => {
		const { fns, sinks } = load();
		fns.render_bulk_results({
			total: 1,
			processed: 0,
			already_processed: 0,
			skipped: 0,
			errors: 1,
			details: [{ status: 'error', payment_id: IMG, error: SVG }]
		});
		const box = parse(sinks.msgprint[0].message);
		expectNoInjection(box);
		const cells = [...box.querySelectorAll('tbody td')].map((td) => td.textContent);
		expect(cells.slice(-2)).toEqual([IMG, SVG]);
	});
});

describe('render_bulk_results says what is booked, what failed and what was not tried (#4935)', () => {
	const row = (payment_id, status, booked, error) => ({ payment_id, status, booked, error });

	function show(data) {
		const { fns, sinks } = load();
		fns.render_bulk_results({ already_processed: 0, skipped: 0, not_tried: 0, stopped: null, ...data });
		return { shown: sinks.msgprint[0], box: parse(sinks.msgprint[0].message) };
	}

	const rows_of = (box, selector) =>
		[...box.querySelectorAll(`${selector} tbody tr`)].map((tr) =>
			[...tr.querySelectorAll('td')].map((td) => td.textContent.trim())
		);

	test('a run that stopped names the reason and every payment', () => {
		const { shown, box } = show({
			total: 4,
			processed: 1,
			errors: 2,
			not_tried: 1,
			stopped: IMG,
			details: [
				row('tr_1', 'success', true),
				row('tr_2', 'error', true, 'history failed'),
				row('tr_3', 'error', false, 'deadlock'),
				row(SVG, 'not_tried', false)
			]
		});
		expectNoInjection(box);
		expect(shown.title).toBe('Bulk Processing Stopped');
		expect(shown.indicator).toBe('red');
		expect(box.querySelector('.bulk-stopped').textContent).toContain(IMG);
		expect(box.querySelector('.bulk-not-tried-count').textContent).toBe('1');
		expect(rows_of(box, '.bulk-payments')).toEqual([
			['Processed', 'Yes', 'tr_1', ''],
			['Error', 'Yes', 'tr_2', 'history failed'],
			['Error', 'No', 'tr_3', 'deadlock'],
			['Not tried', 'No', SVG, '']
		]);
	});

	test('a run without errors shows no list and no warning', () => {
		const { shown, box } = show({ total: 1, processed: 1, errors: 0, details: [row('tr_1', 'success', true)] });
		expect(shown.title).toBe('Bulk Processing Completed Successfully');
		expect(shown.indicator).toBe('green');
		expect(box.querySelector('.bulk-stopped, .bulk-payments')).toBeNull();
	});

	test('a run with an error that went on lists the payments', () => {
		const { shown, box } = show({
			total: 2,
			processed: 1,
			errors: 1,
			details: [row('tr_1', 'success', true), row('tr_2', 'error', false, 'no')]
		});
		expect(shown.title).toBe('Bulk Processing Completed with Errors');
		expect(shown.indicator).toBe('orange');
		expect(box.querySelector('.bulk-stopped')).toBeNull();
		expect(rows_of(box, '.bulk-payments')).toHaveLength(2);
	});

	test('messages of a payment are in its row, after the error', () => {
		const { box } = show({
			total: 2,
			processed: 1,
			errors: 1,
			details: [
				{ ...row('tr_1', 'success', true), messages: ['check this', SVG] },
				{ ...row('tr_2', 'error', false, 'no'), messages: [IMG] }
			]
		});
		expectNoInjection(box);
		expect(rows_of(box, '.bulk-payments')).toEqual([
			['Processed', 'Yes', 'tr_1', `check this ${SVG}`],
			['Error', 'No', 'tr_2', `no ${IMG}`]
		]);
	});

	test('a run without errors shows the list if a payment has a message', () => {
		const { shown, box } = show({
			total: 1,
			processed: 1,
			errors: 0,
			details: [{ ...row('tr_1', 'success', true), messages: ['check this'] }]
		});
		expect(shown.title).toBe('Bulk Processing Completed Successfully');
		expect(rows_of(box, '.bulk-payments')).toEqual([['Processed', 'Yes', 'tr_1', 'check this']]);
	});

	test('a run without errors and with empty messages shows no list', () => {
		const { box } = show({
			total: 1,
			processed: 1,
			errors: 0,
			details: [{ ...row('tr_1', 'success', true), messages: [] }]
		});
		expect(box.querySelector('.bulk-payments')).toBeNull();
	});

	test('without an answer staff read that payments can be booked', () => {
		const { fns, sinks } = load();
		sinks.failure = 'no network';
		const p = page();
		p.processable_payment_ids = ['tr_1'];
		fns.process_bulk_payments(p);
		expect(sinks.msgprint[0].message).toContain('can already be booked');
		expect(sinks.msgprint[0].message).toContain('Run Discovery');
	});
});

describe('the answer for one payment (#4944)', () => {
	function process(data, success = false) {
		const { fns, sinks } = load();
		sinks.response = { success, data };
		fns.process_single_payment('tr_1', page());
		return { shown: sinks.msgprint[0], box: parse(sinks.msgprint[0].message) };
	}

	test('a booked payment with an error says both, and names the booking', () => {
		const { shown, box } = process({ status: 'error', booked: true, error: SVG, bank_transaction: IMG });
		expectNoInjection(box);
		expect(box.textContent).toContain('This payment is booked');
		expect(box.textContent).toContain(IMG);
		expect(box.textContent).toContain(SVG);
		expect(shown.title).toBe('Payment Is Booked');
		expect(shown.indicator).toBe('orange');
	});

	test('without a name of the booking no name is shown', () => {
		const { box } = process({ status: 'error', booked: true, error: 'history failed' });
		expect(box.textContent).toBe('This payment is booked.history failed');
	});

	test('a payment that was already processed is booked, without an unknown error', () => {
		const { box } = process({ status: 'already_processed', booked: true, payment_entry: 'PE-1', error: null });
		expect(box.textContent).toBe('This payment is booked: PE-1.');
	});

	test('a payment that is not booked shows only the error', () => {
		const { shown, box } = process({ status: 'error', booked: false, error: 'deadlock' });
		expect(box.textContent).toBe('deadlock');
		expect(shown.title).toBe('Processing Failed');
		expect(shown.indicator).toBe('red');
	});

	test('messages of the payment are under the text, for each kind of answer', () => {
		const messages = ['check this', SVG];
		const text = `check this ${SVG}`;
		const cases = [
			[{ status: 'success', booked: true, messages }, true, `Payment processed successfully ${text}`],
			[{ status: 'error', booked: false, error: 'no', messages }, false, `no ${text}`],
			[{ status: 'error', booked: true, error: 'no', messages }, false, `This payment is booked.no ${text}`],
			[{ status: 'already_processed', booked: true, messages }, false, `This payment is booked.${text}`]
		];
		cases.forEach(([data, success, expected]) => {
			const { box } = process(data, success);
			expectNoInjection(box);
			expect(box.textContent).toBe(expected);
		});
	});

	test('a success stays a success', () => {
		const { shown } = process({ status: 'success', booked: true }, true);
		expect(shown.message).toBe('Payment processed successfully');
	});

	test('without an answer the page is not frozen, and the payment can be booked', () => {
		const { fns, sinks } = load();
		sinks.failure = 'no network';
		fns.process_single_payment('tr_1', page());
		expect(sinks.freeze_count).toBe(0);
		expect(sinks.msgprint[0].message).toContain('can already be booked');
		expect(sinks.msgprint[0].message).toContain('Run Discovery');
	});
});

describe('every call releases the page (#4948)', () => {
	const calls = {
		run_discovery: (fns) => fns.run_discovery(page()),
		process_payment: (fns) => fns.process_single_payment('tr_1', page()),
		process_bulk_payments: (fns) => fns.process_bulk_payments({ ...page(), processable_payment_ids: ['tr_1'] })
	};
	const cases = Object.keys(calls).flatMap((name) => Object.keys(FAILURES).map((failure) => [name, failure]));

	test.each(cases)('%s after: %s', (name, failure) => {
		const { fns, sinks } = load();
		sinks.failure = failure;
		calls[name](fns);
		expect(sinks.calls).toEqual([name]);
		expect(sinks.freeze_texts).toHaveLength(1);
		expect(sinks.freeze_count).toBe(0);
		// The page adds its own message only where Frappe calls its error handler
		expect(sinks.msgprint.map((m) => m.title)).toEqual(FAILURES[failure] ? ['Error'] : []);
	});

	test.each(Object.keys(calls))('%s after an answer', (name) => {
		const { fns, sinks } = load();
		sinks.response = { success: false, error: 'no' };
		calls[name](fns);
		expect(sinks.freeze_texts).toHaveLength(1);
		expect(sinks.freeze_count).toBe(0);
	});

	test('after a success the page says that it is searching again', () => {
		const { fns, sinks } = load();
		sinks.response = { success: true, data: { status: 'success', booked: true } };
		fns.process_single_payment('tr_1', page());
		sinks.timers.forEach((action) => action());
		expect(sinks.calls).toEqual(['process_payment', 'run_discovery']);
		expect(sinks.freeze_texts).toEqual(['Processing payment...', 'Discovering payments...']);
		expect(sinks.freeze_count).toBe(0);
	});
});

describe('a skipped payment shows its reason (#4948)', () => {
	function skipped(data) {
		const { fns, sinks } = load();
		sinks.response = { success: false, data: { status: 'skipped', booked: false, error: null, ...data } };
		fns.process_single_payment('tr_1', page());
		return { shown: sinks.msgprint[0], box: parse(sinks.msgprint[0].message) };
	}

	test.each([
		['dues', { payment_status: 'open', skipped_reason: "Payment status is 'open', not 'paid'" }],
		['webshop order', { payment_status: 'open', message: "Payment status is 'open', not 'paid'" }],
		['donation', { message: "Payment status 'open' not processable" }]
	])('a payment that is not paid: %s', (_kind, data) => {
		const { shown, box } = skipped(data);
		expect(box.textContent).toBe('Mollie has not received the money for this payment (status: open).');
		expect(shown.title).toBe('Payment Skipped');
		expect(shown.indicator).toBe('orange');
	});

	test('another reason is shown as the server gives it, as text', () => {
		const reason = `Payment Entry was cancelled by staff; not booked again ${IMG}`;
		const { box } = skipped({ payment_status: 'paid', skipped_reason: reason });
		expectNoInjection(box);
		expect(box.textContent).toBe(reason);
	});

	test('the status of Mollie is text', () => {
		const { box } = skipped({ payment_status: SVG });
		expectNoInjection(box);
		expect(box.textContent).toContain(SVG);
	});

	test('a skipped payment that is booked says both', () => {
		const { shown, box } = skipped({
			booked: true,
			bank_transaction: 'BT-1',
			payment_status: 'paid',
			skipped_reason: 'Payment Entry was cancelled by staff; not booked again'
		});
		expect(shown.title).toBe('Payment Is Booked');
		expect(box.textContent).toBe(
			'This payment is booked: BT-1.Payment Entry was cancelled by staff; not booked again'
		);
	});

	test('without a reason the page says so', () => {
		expect(skipped({}).box.textContent).toBe('The server gave no reason.');
	});

	test('the list of several payments shows the reason too', () => {
		const { fns, sinks } = load();
		fns.render_bulk_results({
			total: 2,
			errors: 1,
			skipped: 1,
			details: [
				{ payment_id: 'tr_1', status: 'error', booked: false, error: 'no' },
				{ payment_id: 'tr_2', status: 'skipped', booked: false, message: `not booked; staff alerted ${SVG}` }
			]
		});
		const box = parse(sinks.msgprint[0].message);
		expectNoInjection(box);
		expect(box.querySelector('.bulk-payments tbody tr:last-child td:last-child').textContent).toBe(
			`not booked; staff alerted ${SVG}`
		);
	});
});
