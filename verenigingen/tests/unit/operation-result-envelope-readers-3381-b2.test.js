/* eslint-env jest */
/* eslint-disable no-new-func -- the shipped page scripts are plain browser JS inside Jinja templates; evaluating them is the only way to drive the real code. */
/**
 * @fileoverview JS/HTML readers of OperationResult endpoints that read the envelope FLAT (#3381, batch 2)
 *
 * Wire shape (to_dict(scrub_sensitive=True)): success `{success, data, meta:{message}}`,
 * failure `{success:false, error:{message, errors?}, meta?}`. A failure's text is `error.message`; a flat
 * `error_message` / `message` is undefined and `error` is an OBJECT.
 *
 * Fixtures: tests/fixtures/operation_result_envelopes_3381_b2.json (each entry's `source` says whether it was
 * captured from the real endpoint or DERIVED). Each test loads the REAL page script and the REAL
 * operation-result-helpers.js and drives the real function with a stubbed `frappe.call`.
 */
const fs = require('fs');
const path = require('path');

const APP = path.resolve(__dirname, '..', '..');
const HELPERS = path.join(APP, 'public/js/utils/operation-result-helpers.js');
const FIXTURES = require('../fixtures/operation_result_envelopes_3381_b2.json');

const env = (key) => {
	if (!FIXTURES[key]) throw new Error(`no fixture ${key}`);
	return JSON.parse(JSON.stringify(FIXTURES[key].envelope));
};
const BAD = ['[object Object]', 'undefined'];
const expectClean = (text) => BAD.forEach((bad) => expect(text).not.toContain(bad));

global.frappe = global.frappe || {};
global.frappe.provide = function provide(dotted) {
	let obj = global;
	for (const part of dotted.split('.')) {
		obj[part] = obj[part] || {};
		obj = obj[part];
	}
	return obj;
};
global.__ = (s, args) => (args ? String(s).replace(/\{(\d+)\}/g, (_m, i) => args[i]) : s);
require(HELPERS);

/** Evaluate the inline <script> block of an HTML page that contains `marker`. */
function pageScript(rel, marker) {
	const blocks = [
		...fs.readFileSync(path.join(APP, rel), 'utf8').matchAll(/<script\b[^>]*>([\s\S]*?)<\/script\b[^>]*>/gi)
	].map((m) => m[1]);
	const block = blocks.find((b) => b.includes(marker));
	if (!block) throw new Error(`page script with ${marker} not found in ${rel}`);
	return block
		.replace(/\{\{[^}]*\}\}/g, "''")
		.replace(/\{%[^%]*%\}/g, '')
		.replace(/\{#[^#]*#\}/g, '');
}

/** document whose getElementById lazily creates a real element, so a page script finds every id it asks for. */
function lazyDocument() {
	const cache = {};
	return new Proxy(document, {
		get(target, prop) {
			if (prop === 'getElementById') {
				return (id) => {
					if (!cache[id]) {
						cache[id] = document.createElement('div');
						cache[id].id = id;
						cache[id].reset = () => {};
						document.body.appendChild(cache[id]);
					}
					return cache[id];
				};
			}
			const value = target[prop];
			return typeof value === 'function' ? value.bind(target) : value;
		}
	});
}

/** frappe stub whose call() answers every request with `message` and records dialogs/alerts. */
function stubFrappe(message) {
	const dialogs = [];
	return {
		dialogs,
		frappe: {
			call(opts) {
				opts.callback({ message });
				return { fail() {} };
			},
			ready() {},
			realtime: { on() {} },
			msgprint: (m) => dialogs.push(m),
			show_alert: (m) => dialogs.push(m),
			confirm: (_msg, yes) => yes()
		}
	};
}

/* ------------------------------------------------------------------ www/mollie_subscription_audit.html */

describe('mollie_subscription_audit.html readers', () => {
	const REL = 'www/mollie_subscription_audit.html';

	function load(message) {
		document.body.innerHTML = '';
		const { frappe, dialogs } = stubFrappe(message);
		const script = pageScript(REL, 'function runAudit');
		const factory = new Function(
			'frappe',
			'document',
			`${script}\n;return { runAudit, loadDefaultWebhook, fetchActiveSubscriptions, executeWebhookUpdate };`
		);
		return { page: factory(frappe, lazyDocument()), dialogs };
	}

	test('run_audit failure shows error.message, not "[object Object]" (error is an object)', () => {
		const { page, dialogs } = load(env('run_audit.fail'));
		page.runAudit();
		expect(dialogs).toHaveLength(1);
		expect(dialogs[0].message).toContain('Unable to complete subscription audit.');
		expectClean(dialogs[0].message);
	});

	test('get_default_webhook_url failure shows error.message, not the generic fallback', () => {
		const { page, dialogs } = load(env('get_default_webhook_url.fail'));
		page.loadDefaultWebhook();
		expect(dialogs[0].message).toBe('Failed to retrieve webhook URL from Mollie Settings');
	});

	test('get_active_subscriptions_with_webhooks failure shows error.message', () => {
		const { page, dialogs } = load(env('get_active_subscriptions.fail'));
		page.fetchActiveSubscriptions();
		expect(dialogs[0].message).toBe('Failed to fetch subscriptions from Mollie');
	});

	test.each([
		['bulk_update.fail', 'No subscriptions provided'],
		['bulk_update.fail_invalid_json', 'Invalid JSON format']
	])('bulk_update_subscription_webhooks failure (%s) shows error.message', (key, expected) => {
		const { page, dialogs } = load(env(key));
		page.executeWebhookUpdate([{ customer_id: 'cst_1', subscription_id: 'sub_1' }], 'https://example.org/h');
		expect(dialogs[0].message).toBe(expected);
	});

	test('server error text is HTML-escaped before it reaches the msgprint dialog (raw HTML sink)', () => {
		const hostile = env('run_audit.fail');
		hostile.error.message = '<img src=x onerror=alert(1)>';
		const { page, dialogs } = load(hostile);
		page.runAudit();
		expect(dialogs[0].message).not.toContain('<img');
		expect(dialogs[0].message).toContain('&lt;img');
	});

	test('get_default_webhook_url success fills the input (control)', () => {
		const { page } = load(env('get_default_webhook_url.ok'));
		page.loadDefaultWebhook();
		expect(document.getElementById('webhook-url-input')).not.toBeNull();
		expect(document.getElementById('webhook-mode-info').textContent).toContain('Test mode webhook URL');
	});

	test('control: a failure with no text at all falls back to the default', () => {
		const { page, dialogs } = load({ success: false, error: {} });
		page.runAudit();
		expect(dialogs[0].message).toBe('Audit failed');
	});
});

/* ------------------------------------------------------------------ templates/pages/payment_plans.html */

describe('payment_plans.html readers (get_member_payment_plans, request_payment_plan)', () => {
	const REL = 'templates/pages/payment_plans.html';
	let doc;

	function load(message) {
		document.body.innerHTML = '';
		const { frappe } = stubFrappe(message);
		const script = pageScript(REL, 'function loadPaymentPlans');
		const factory = new Function(
			'frappe',
			'document',
			`${script}\n;return { loadPaymentPlans, handlePaymentPlanRequest };`
		);
		doc = lazyDocument();
		return { page: factory(frappe, doc) };
	}
	const alertText = () => doc.getElementById('alert-container').textContent;

	test('loadPaymentPlans failure shows error.message to the member, not the generic fallback', () => {
		const { page } = load(env('get_member_payment_plans.fail'));
		page.loadPaymentPlans();
		expect(alertText()).toContain('No member record found for current user');
		expect(alertText()).not.toContain('Failed to load payment plans');
	});

	test('server error text is HTML-escaped in the member-facing alert (raw innerHTML sink)', () => {
		const hostile = env('get_member_payment_plans.fail');
		hostile.error.message = '<img src=x onerror=alert(1)>';
		const { page } = load(hostile);
		page.loadPaymentPlans();
		const html = doc.getElementById('alert-container').innerHTML;
		expect(html).toContain('&lt;img');
		expect(html).not.toContain('<img');
	});

	test('loadPaymentPlans success does not raise an alert (control)', () => {
		const { page } = load(env('get_member_payment_plans.ok'));
		page.loadPaymentPlans();
		expect(alertText()).toBe('');
	});

	function submit(message) {
		const { page } = load(message);
		document.body.insertAdjacentHTML(
			'beforeend',
			'<form id="f"><input name="total_amount" value="100"><input name="installments" value="3"><input name="frequency" value="Monthly"><input name="reason" value="x"></form>'
		);
		const form = document.getElementById('f');
		page.handlePaymentPlanRequest({ preventDefault() {}, target: form });
	}

	test('request_payment_plan failure shows error.message', () => {
		submit(env('request_payment_plan.fail'));
		expect(alertText()).toContain('No member record found for current user');
		expect(alertText()).not.toContain('Failed to submit payment plan request');
	});

	test('request_payment_plan success shows the server meta.message', () => {
		const ok = env('request_payment_plan.ok');
		submit(ok);
		expect(alertText()).toContain(ok.meta.message);
	});
});

/* ------------------------------------------------------------------ templates/pages/payment_dashboard.html */

describe('payment_dashboard.html downloadReceipt', () => {
	const REL = 'templates/pages/payment_dashboard.html';
	let doc;

	function load(message) {
		document.body.innerHTML = '';
		const { frappe } = stubFrappe(message);
		// The dashboard script mixes Jinja into JS strings, so lift only the two real functions under test.
		const script = ['function downloadReceipt', 'function showMessage']
			.map((name) => {
				const src = pageScript(REL, name);
				const start = src.indexOf(name);
				const end = src.indexOf('\n}\n', start) + 3;
				return src.slice(start, end);
			})
			.join('\n');
		const factory = new Function('frappe', 'document', `${script}\n;return { downloadReceipt };`);
		doc = lazyDocument();
		return { page: factory(frappe, doc) };
	}
	const shownText = () => doc.getElementById('message-container').textContent.trim();
	const shownClass = () => doc.getElementById('message-container').firstElementChild.className;

	test('a failed envelope is reported as an error with error.message, not as a successful download', () => {
		const { page } = load(env('download_payment_receipt.fail'));
		page.downloadReceipt('NOSUCH');
		expect(shownText()).toContain('Payment entry not found');
		expect(shownText()).not.toContain('downloaded successfully');
		expect(shownClass()).toContain('danger');
	});

	test('server error text is HTML-escaped in the message banner (raw innerHTML sink)', () => {
		const hostile = env('download_payment_receipt.fail');
		hostile.error.message = '<img src=x onerror=alert(1)>';
		const { page } = load(hostile);
		page.downloadReceipt('NOSUCH');
		const html = doc.getElementById('message-container').innerHTML;
		expect(html).toContain('&lt;img');
		expect(html).not.toContain('<img');
	});

	test('a success envelope still reports success (control)', () => {
		const { page } = load(env('download_payment_receipt.ok'));
		page.downloadReceipt('PE-1');
		expect(shownText()).toBe('Receipt downloaded successfully');
		expect(shownClass()).toContain('success');
	});
});
