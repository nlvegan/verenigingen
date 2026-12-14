/* eslint-disable no-eval, no-new-func -- the shipped page scripts are plain browser JS inside templates; evaluating them is the only way to drive the real code. */
/**
 * @fileoverview www/batch-optimizer.html and www/chapter.html must not turn server text into
 * markup or script (issue #2586, siblings of #2413).
 *
 * Like staff-pages-xss-escaping.test.js this extracts the REAL inline <script> from the
 * template, drives it with tainted API data and PARSES the produced HTML: the property is
 * "no payload element exists / the handler gets the name verbatim", not a substring.
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '../../..');
const PAYLOAD = '"\'><img src=x onerror=alert(1)>';
// Breaks out of a single-quoted JS string inside an inline handler. encodeURIComponent does
// not touch the quote, so the old chapter.html handler ran this.
const BREAKOUT = "x');window.__pwned=1;('";

function read(rel) {
	return fs.readFileSync(path.join(ROOT, rel), 'utf8');
}

function pageScript(rel, marker) {
	const blocks = [...read(rel).matchAll(/<script\b[^>]*>([\s\S]*?)<\/script\b[^>]*>/gi)].map((m) => m[1]);
	const block = blocks.find((b) => b.includes(marker));
	if (!block) throw new Error(`no inline <script> containing ${marker} in ${rel}`);
	return block
		.replace(/\{\{\s*_\(\s*"([^"]*)"\s*\)\s*\}\}/g, '$1')
		.replace(/\{\{[^}]*\}\}/g, "''")
		.replace(/\{%[^%]*%\}/g, '');
}

function installHelpers() {
	window.frappe = window.frappe || {};
	window.frappe.provide = (ns) => {
		ns.split('.').reduce((o, k) => (o[k] = o[k] || {}), window);
	};
	window.eval(read('verenigingen/public/js/utils/operation-result-helpers.js'));
}

function skeletonFor(script, extraIds = []) {
	const ids = new Set([...script.matchAll(/getElementById\('([^']+)'\)/g)].map((m) => m[1]).concat(extraIds));
	document.body.innerHTML = [...ids].map((id) => `<div id="${id}"></div>`).join('');
}

function noInjectedElements(root) {
	return { img: !!root.querySelector('img'), onerror: !!root.querySelector('[onerror]') };
}
const CLEAN = { img: false, onerror: false };

const realAddEventListener = document.addEventListener;

beforeEach(() => {
	delete window.__pwned;
	document.addEventListener = function (type, fn, ...rest) {
		if (type !== 'DOMContentLoaded') realAddEventListener.call(this, type, fn, ...rest);
	};
	installHelpers();
});

afterEach(() => {
	document.addEventListener = realAddEventListener;
	document.body.innerHTML = '';
});

describe('www/batch-optimizer.html', () => {
	const REL = 'verenigingen/www/batch-optimizer.html';
	let msgprint;

	function load() {
		const script = pageScript(REL, 'function generatePreviewHtml');
		skeletonFor(script);
		msgprint = jest.fn();
		Object.assign(window.frappe, { msgprint, call: jest.fn() });
		window.__ = (s) => String(s);
		window.eval(script);
	}

	const batch = () => ({
		batch_number: PAYLOAD,
		name: PAYLOAD,
		batch_type: PAYLOAD,
		risk_level: PAYLOAD,
		invoice_count: PAYLOAD,
		total_amount: 10,
		customers: [],
		sample_invoices: [PAYLOAD, PAYLOAD]
	});

	test('the preview renders tainted batch fields as text', () => {
		load();
		const html = window.generatePreviewHtml({
			preview: [batch()],
			eligible_invoices: PAYLOAD,
			total_amount: 10
		});
		const box = document.createElement('div');
		box.innerHTML = html;
		expect(noInjectedElements(box)).toEqual(CLEAN);
		// Control: the payload text is still shown, escaped, not dropped.
		expect(box.textContent).toContain(PAYLOAD);
	});

	test('the creation results render tainted message and batch fields as text', () => {
		load();
		window.displayCreationResults({
			message: PAYLOAD,
			batches_created: PAYLOAD,
			optimization_report: {
				summary: {
					efficiency_score: PAYLOAD,
					average_batch_size: PAYLOAD,
					average_batch_amount: 10
				},
				batch_details: [batch()]
			}
		});
		const out = document.getElementById('creation-results');
		expect(noInjectedElements(out)).toEqual(CLEAN);
		expect(out.textContent).toContain(PAYLOAD);
		// the batch link carries the name URL-encoded, never as raw attribute text
		const link = out.querySelector('a[href^="/app/direct-debit-batch/"]');
		if (link) expect(link.getAttribute('href')).toBe(`/app/direct-debit-batch/${encodeURIComponent(PAYLOAD)}`);
	});

	test('a server error shown through msgprint is escaped', () => {
		load();
		window.frappe.call = (opts) =>
			// success:true with the failure under data: unwrapOperationResult yields an object
			// whose own `success` is unset, which is the path that prints data.error.
			opts.callback({ message: { success: true, data: { error: PAYLOAD } } });
		window.confirm = () => true;
		window.createOptimalBatches();
		expect(msgprint).toHaveBeenCalledTimes(1);
		const box = document.createElement('div');
		box.innerHTML = msgprint.mock.calls[0][0];
		expect(noInjectedElements(box)).toEqual(CLEAN);
		expect(box.textContent).toContain(PAYLOAD);
	});
});

describe('www/chapter.html', () => {
	const REL = 'verenigingen/www/chapter.html';

	async function renderChapters(names) {
		const script = pageScript(REL, 'function displayChapterList');
		skeletonFor(script, ['all-chapters', 'my-chapters', 'available-chapters']);
		window.frappe.csrf_token = 'x';
		window.fetch = jest.fn(() =>
			Promise.resolve({
				ok: true,
				json: () =>
					Promise.resolve({
						message: {
							success: true,
							chapters: names.map((n) => ({ name: n, introduction: PAYLOAD, region: PAYLOAD })),
							user_chapters: [],
							user: 'member@example.com',
							member: 'MEM-1'
						}
					})
			})
		);
		window.confirm = () => false;
		window.alert = jest.fn();
		window.eval(script);
		window.loadChapters();
		await new Promise((r) => setTimeout(r, 0));
		await new Promise((r) => setTimeout(r, 0));
	}

	test('chapter text renders as text', async () => {
		await renderChapters([PAYLOAD]);
		const box = document.getElementById('available-chapters');
		expect(noInjectedElements(box)).toEqual(CLEAN);
		// Control: a card was really rendered for the tainted chapter.
		expect(box.textContent).toContain(PAYLOAD);
	});

	test('a chapter name with a quote cannot break out of the join button handler', async () => {
		let asked;
		await renderChapters([BREAKOUT]);
		window.confirm = (m) => {
			asked = m;
			return false;
		};
		const button = document.querySelector('#available-chapters button');
		expect(button).not.toBeNull();
		window.event = { target: button };
		// Run the handler exactly as the browser would: the attribute text is compiled as code.
		new Function('event', button.getAttribute('onclick')).call(button, window.event);
		expect(window.__pwned).toBeUndefined();
		// The handler received the name verbatim (control: it reached joinChapter at all).
		expect(asked).toContain(BREAKOUT);
	});
});
