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

function load() {
	const sinks = { html: {}, msgprint: [], confirm: [], response: null };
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
		// The server answers with sinks.response; the page's own callback runs for real.
		call: (opts) => opts.callback({ message: sinks.response }),
		dom: { freeze: () => {}, unfreeze: () => {} },
		confirm: (message, action) => {
			sinks.confirm.push(message);
			action();
		}
	};
	const fns = vm.compileFunction(
		`${SRC}\nreturn { render_results, render_bulk_results, run_discovery, process_single_payment, process_bulk_payments };`,
		['frappe', '$', '__']
	)(frappeStub, $stub, (s, args) => (args || []).reduce((out, v, i) => out.replace(`{${i}}`, v), s));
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
