/* eslint-env jest */
/* eslint-disable no-new-func -- the shipped page scripts are plain browser JS inside Jinja templates; evaluating them is the only way to drive the real code. */
/**
 * @fileoverview JS/HTML readers of OperationResult endpoints that read the envelope FLAT (#3381, batch 1)
 *
 * Endpoints behind @critical_api / @high_security_api / @standard_api return
 * `OperationResult.to_dict(scrub_sensitive=True)`, the NESTED schema:
 *
 *   success: {success: true,  timestamp, data: {...}, meta: {message}}
 *   failure: {success: false, timestamp, error: {message, errors?, code?}, meta?: {...}}
 *
 * Only `success` is a top-level key. `r.message.message`, `r.message.error_message`, `r.message.file_url`,
 * `r.message.fixed_count` and `r.message.error` (an OBJECT, so "[object Object]" once escaped) are all wrong.
 *
 * The fixtures in tests/fixtures/operation_result_envelopes_3381.json were captured from the real decorated
 * endpoints on a test site (each entry's `source` says how; "DERIVED" entries are the real `to_dict`
 * serialisation of a hand-written payload). Each test loads the REAL shipped file/page script in a sandbox,
 * supplies only browser globals plus the REAL operation-result-helpers.js (what the desk / web_include_js loads),
 * and drives the real function with a stubbed `frappe.call`.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const APP = path.resolve(__dirname, '..', '..');
const HELPERS = path.join(APP, 'public/js/utils/operation-result-helpers.js');
const FIXTURES = require('../fixtures/operation_result_envelopes_3381.json');

const env = (key) => {
	if (!FIXTURES[key]) throw new Error(`no fixture ${key}`);
	return JSON.parse(JSON.stringify(FIXTURES[key].envelope));
};
const BAD = ['[object Object]', 'undefined'];
const expectClean = (text) => BAD.forEach((bad) => expect(text).not.toContain(bad));

// Production supplies these through operation-result-helpers.js (app_include_js / web_include_js).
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

const answer = (message) => ({
	call(opts) {
		opts.callback({ message });
		return { fail() {} };
	}
});

/** Run a desk script (doctype / report controller) in a vm and return its named top-level functions. */
function loadDeskFile(rel, fnNames) {
	const alerts = [];
	const msgprints = [];
	const opened = [];
	const sandbox = {
		console,
		window: {},
		document: {},
		__: global.__,
		$: () => ({ on: () => ({}), find: () => ({}) }),
		jQuery: () => ({}),
		frappe: {
			provide(p) {
				let o = sandbox;
				p.split('.').forEach((k) => {
					o[k] = o[k] || {};
					o = o[k];
				});
				return o;
			},
			ui: {
				form: { on: () => {} },
				Dialog: function Dialog() {
					return { show() {}, hide() {} };
				}
			},
			query_reports: {},
			listview_settings: {},
			datetime: new Proxy({ get_today: () => '2026-12-03' }, { get: (t, k) => (k in t ? t[k] : (d) => d) }),
			utils: { escape_html: (s) => global.escapeHtml(s) },
			show_alert: (a) => alerts.push(a),
			msgprint: (m) => msgprints.push(m),
			confirm: (_msg, yes) => yes(),
			call: () => {}
		}
	};
	sandbox.window.open = (url) => opened.push(url);
	sandbox.open = sandbox.window.open;
	vm.createContext(sandbox);
	vm.runInContext(fs.readFileSync(HELPERS, 'utf8'), sandbox);
	['unwrapOperationResult', 'getErrorMessage', 'getSuccessMessage'].forEach((n) => {
		sandbox[n] = sandbox.window[n];
	});
	const exportLine = fnNames.length ? `\n;globalThis.__fns = {${fnNames.join(', ')}};` : '';
	vm.runInContext(fs.readFileSync(path.join(APP, rel), 'utf8') + exportLine, sandbox);
	return { fns: sandbox.__fns, alerts, msgprints, opened, sandbox };
}

/* ------------------------------------------------------------------ dues-invoice-manager.html */

describe('dues-invoice-manager.html readers (check_member_dues_status, generate_missing_invoices, validate_sepa_eligibility)', () => {
	const REL = 'www/dues-invoice-manager.html';

	function run(fnName, message) {
		window.HTMLElement.prototype.scrollIntoView = () => {};
		document.body.innerHTML = [
			'status-spinner',
			'generation-spinner',
			'sepa-spinner',
			'results-panel',
			'results-content',
			'analysis-results',
			'analysis-content'
		]
			.map((id) => `<div id="${id}" class="hidden"></div>`)
			.join('');
		const script = pageScript(REL, 'function generateMissingInvoices');
		const factory = new Function(
			'frappe',
			'confirm',
			`${script}\n;workflowConfig = { can_generate_invoices: true, period_start: '2026-12-01', period_end: '2026-12-31' };
			return { checkMemberStatus, generateMissingInvoices, validateSepaEligibility };`
		);
		const page = factory(answer(message), () => true);
		page[fnName]();
		return document.getElementById('results-content').textContent;
	}

	test('check_member_dues_status failure shows error.message, not "[object Object]"', () => {
		const out = run('checkMemberStatus', env('check_member_dues_status.fail'));
		expect(out).toContain('Failed to check member dues status: injected fault');
		expectClean(out);
	});

	test('check_member_dues_status success still renders the analysis (control)', () => {
		const out = run('checkMemberStatus', env('check_member_dues_status.ok'));
		expect(out).toContain('Status Check Complete');
	});

	test('generate_missing_invoices success shows the server meta.message', () => {
		const out = run('generateMissingInvoices', env('generate_missing_invoices.ok'));
		expect(out).toContain('Invoice generation started in background. Check RQ Job List for progress.');
		expect(out).not.toContain('Job queued successfully');
	});

	test('generate_missing_invoices failure shows error.message', () => {
		const out = run('generateMissingInvoices', env('generate_missing_invoices.fail'));
		expect(out).toContain('Generation Failed');
		expect(out).toContain('Failed to generate invoices: queue unavailable');
		expect(out).not.toContain('Failed to queue invoice generation.');
	});

	test('generate_missing_invoices failure lists error.errors when the server sends them', () => {
		const message = env('generate_missing_invoices.fail');
		message.error.errors = ['member-A: no dues schedule', 'member-B: no mandate'];
		document.body.innerHTML = '';
		run('generateMissingInvoices', message);
		const items = [...document.querySelectorAll('#results-content li')].map((li) => li.textContent);
		expect(items).toEqual(['member-A: no dues schedule', 'member-B: no mandate']);
	});

	test('validate_sepa_eligibility failure shows error.message, not "[object Object]"', () => {
		const out = run('validateSepaEligibility', env('validate_sepa_eligibility.fail'));
		expect(out).toContain('Failed to validate SEPA eligibility: injected fault');
		expectClean(out);
	});

	test('validate_sepa_eligibility success still renders the summary (control)', () => {
		const out = run('validateSepaEligibility', env('validate_sepa_eligibility.ok'));
		expect(out).toContain('SEPA Validation Complete');
		expect(out).toContain('Total Checked: 0');
	});
});

/* ------------------------------------------------------------------ mollie_member_reconciliation.html */

describe('mollie_member_reconciliation.html readers (get_member_reconciliation_data, update_member_mollie_fields)', () => {
	const REL = 'www/mollie_member_reconciliation.html';

	function load(message) {
		document.body.innerHTML = '';
		const alerts = [];
		const frappe = {
			...answer(message),
			ready() {},
			show_alert: (a) => alerts.push(a),
			msgprint: (m) => alerts.push(m)
		};
		const script = pageScript(REL, 'function runReconciliation');
		const factory = new Function(
			'frappe',
			'document',
			'confirm',
			`${script}\n;return { runReconciliation, applyQuickFix, setMemberSubscription, applyQuickFixAsync };`
		);
		return { page: factory(frappe, lazyDocument(), () => true), alerts, doc: document };
	}

	test('runReconciliation failure shows error.message, not "[object Object]"', () => {
		const { page, doc } = load(env('get_member_reconciliation_data.fail'));
		page.runReconciliation();
		const out = doc.getElementById('status-messages').textContent;
		expect(out).toContain('Unable to complete member reconciliation.');
		expectClean(out);
	});

	test('runReconciliation success reports the member count (control)', () => {
		const { page, doc } = load(env('get_member_reconciliation_data.ok'));
		page.runReconciliation();
		expect(doc.getElementById('status-messages').textContent).toContain('Found 0 members with Mollie data');
	});

	test('applyQuickFix failure alerts with error.message', () => {
		const { page, alerts } = load(env('update_member_mollie_fields.fail'));
		page.applyQuickFix('NOSUCH-MEM', 'sub_x', null, null);
		expect(alerts[0].message).toBe('Update failed: Insufficient permissions to update this member');
		expect(alerts[0].indicator).toBe('red');
	});

	test('applyQuickFix success alerts with the update text (control)', () => {
		const { page, alerts } = load(env('update_member_mollie_fields.ok'));
		page.applyQuickFix('M-1', 'sub_abc', null, null);
		expect(alerts[0]).toEqual({ message: 'Updated mollie_subscription_id for Test Member', indicator: 'green' });
	});

	test('setMemberSubscription failure alerts with error.message', () => {
		const { page, alerts } = load(env('update_member_mollie_fields.fail'));
		page.setMemberSubscription('NOSUCH-MEM', 'sub_x');
		expect(alerts[0].message).toBe('Update failed: Insufficient permissions to update this member');
	});

	test('applyQuickFixAsync rejects with error.message', async () => {
		const { page } = load(env('update_member_mollie_fields.fail'));
		await expect(page.applyQuickFixAsync('NOSUCH-MEM', 'sub_x', null, null)).rejects.toThrow(
			'Insufficient permissions to update this member'
		);
	});

	test('applyQuickFixAsync resolves with the updated member on success (control)', async () => {
		const { page } = load(env('update_member_mollie_fields.ok'));
		const res = await page.applyQuickFixAsync('M-1', 'sub_abc', null, null);
		expect(res.success).toBe(true);
		expect(res.updated_member.member_id).toBe('M-1');
	});
});

/* ------------------------------------------------------------------ mt940_import.html */

describe('mt940_import.html import_mt940_improved reader', () => {
	const REL = 'templates/pages/mt940_import.html';

	function submitImport(message) {
		document.body.innerHTML = '';
		const doc = lazyDocument();
		const frappe = { ...answer(message), msgprint() {} };
		const listeners = {};
		const realAdd = doc.addEventListener.bind(document);
		const fakeDoc = new Proxy(doc, {
			get(target, prop) {
				if (prop === 'addEventListener') return (evt, fn) => (listeners[evt] = fn);
				return target[prop];
			}
		});
		const script = pageScript(REL, "document.addEventListener('DOMContentLoaded'");
		new Function('frappe', 'document', 'FileReader', 'btoa', `${script}`)(
			frappe,
			fakeDoc,
			function FileReader() {
				this.readAsBinaryString = () => this.onload({ target: { result: ':20:X' } });
			},
			(s) => s
		);
		realAdd; // keep jsdom's own listener untouched
		listeners.DOMContentLoaded();
		const fileInput = fakeDoc.getElementById('mt940_file');
		Object.defineProperty(fileInput, 'files', { value: [{ name: 'x.sta' }] });
		const form = fakeDoc.getElementById('mt940-import-form');
		form.dispatchEvent(new window.Event('submit', { cancelable: true }));
		return fakeDoc.getElementById('results-content').innerHTML;
	}

	test('unknown-IBAN failure shows error.message and the extracted IBAN hint (meta.extracted_iban)', () => {
		const out = submitImport(env('import_mt940_improved.fail_unknown_iban'));
		expect(out).toContain('No Bank Account found with IBAN NL91ABNA0417164300');
		expect(out).toContain('<strong>Extracted IBAN:</strong> NL91ABNA0417164300');
		expect(out).not.toContain('Unknown error occurred');
	});

	test('a failure without meta shows error.message and no IBAN hint (control)', () => {
		const out = submitImport(env('import_mt940_improved.fail_no_iban'));
		expect(out).toContain('Could not extract IBAN from MT940 file and no bank account specified');
		expect(out).not.toContain('Extracted IBAN');
	});

	test('the failure text is escaped as text, not markup', () => {
		const message = env('import_mt940_improved.fail_unknown_iban');
		message.error.message = '<img src=x onerror=alert(1)>';
		const out = submitImport(message);
		expect(out).not.toContain('<img');
		expect(out).toContain('&lt;img');
	});

	test('success still renders the import summary (control)', () => {
		const out = submitImport(env('import_mt940_improved.ok'));
		expect(out).toContain('Import Successful!');
		expect(out).toContain('<strong>Transactions Created:</strong> 2');
	});
});

/* ------------------------------------------------------------------ sepa_payment_retry.js */

describe('sepa_payment_retry.js schedule_new_retry (retry_failed_payment)', () => {
	const FILE = 'verenigingen_payments/doctype/sepa_payment_retry/sepa_payment_retry.js';

	function schedule(message) {
		const ctx = loadDeskFile(FILE, ['schedule_new_retry']);
		let cfg;
		ctx.sandbox.frappe.ui.Dialog = function Dialog(c) {
			cfg = c;
			return { show() {}, hide() {} };
		};
		ctx.sandbox.frappe.call = (opts) => opts.callback({ message });
		const frm = { doc: { invoice: 'SINV-1' }, reload_doc() {} };
		ctx.fns.schedule_new_retry(frm);
		cfg.primary_action({});
		return ctx;
	}

	test('success alert carries the server text from meta.message (was undefined)', () => {
		const message = env('retry_failed_payment.ok');
		message.meta.message = 'Retry scheduled for 2026-12-06 (attempt 2 of 3)'; // differs from the code default
		const ctx = schedule(message);
		expect(ctx.alerts[0].message).toBe('Retry scheduled for 2026-12-06 (attempt 2 of 3)');
		expect(ctx.alerts[0].indicator).toBe('green');
	});

	test('failure shows error.message in a red alert instead of staying silent', () => {
		const ctx = schedule(env('retry_failed_payment.fail'));
		expect(ctx.alerts).toHaveLength(1);
		expect(ctx.alerts[0]).toEqual({ message: 'Invoice not found', indicator: 'red' });
	});
});

/* ------------------------------------------------------------------ e_boekhouden_migration.js */

describe('e_boekhouden_migration.js account type review (review_account_types, fix_account_type_issues)', () => {
	const FILE = 'e_boekhouden/doctype/e_boekhouden_migration/e_boekhouden_migration.js';

	function load(message) {
		const ctx = loadDeskFile(FILE, ['check_account_types', 'fix_account_type_issues']);
		ctx.dialogs = [];
		ctx.sandbox.frappe.ui.Dialog = function Dialog(c) {
			ctx.dialogs.push(c);
			return { show() {}, hide() {} };
		};
		ctx.sandbox.frappe.call = (opts) => opts.callback({ message });
		return ctx;
	}

	test('review: a success envelope opens the dialog from data.issues (was a TypeError on r.message.issues)', () => {
		const message = env('review_account_types.ok');
		message.data.issues = [
			{
				account_name: 'Kas',
				current_type: 'Bank',
				suggested_type: 'Cash',
				reason: 'code 10xxx'
			}
		];
		const ctx = load(message);
		ctx.fns.check_account_types({ doc: { company: 'X' } });
		expect(ctx.dialogs).toHaveLength(1);
		expect(ctx.dialogs[0].fields[0].options).toContain('Found 1 potential issues');
		expect(ctx.dialogs[0].primary_action_label).toBe('Fix Issues');
	});

	test('review: no issues -> "Close" dialog (control)', () => {
		const ctx = load(env('review_account_types.ok'));
		ctx.fns.check_account_types({ doc: { company: 'X' } });
		expect(ctx.dialogs[0].primary_action_label).toBe('Close');
	});

	test('review: a failure shows error.message, no dialog', () => {
		const ctx = load(env('review_account_types.fail'));
		ctx.fns.check_account_types({ doc: { company: 'X' } });
		expect(ctx.dialogs).toHaveLength(0);
		expect(ctx.msgprints[0].message).toBe('Failed to review account types');
		expect(ctx.msgprints[0].indicator).toBe('red');
	});

	test('fix: success reports data.fixed_count (was "Fixed undefined")', () => {
		const message = env('fix_account_type_issues.ok');
		message.data.fixed_count = 3;
		const ctx = load(message);
		ctx.fns.fix_account_type_issues([]);
		expect(ctx.msgprints[0].message).toBe('Fixed 3 account type issues.');
	});

	test('fix: a failure shows error.message instead of staying silent', () => {
		const ctx = load(env('fix_account_type_issues.fail'));
		ctx.fns.fix_account_type_issues([{}]);
		expect(ctx.msgprints[0].message).toBe('Failed to fix account type issues');
		expect(ctx.msgprints[0].indicator).toBe('red');
	});
});

/* ------------------------------------------------------------------ ANBI report buttons */

describe('ANBI report export buttons (export_belastingdienst_report, export_agreements, generate_tax_receipts)', () => {
	function buttons(rel, reportName, message) {
		const ctx = loadDeskFile(rel, []);
		ctx.sandbox.frappe.call = (opts) => opts.callback({ message });
		const found = {};
		const report = {
			page: { add_inner_button: (label, fn) => (found[label] = fn) },
			get_filter_values: () => ({}),
			refresh() {}
		};
		ctx.sandbox.frappe.query_reports[reportName].onload(report);
		return { ctx, found };
	}

	const SUMMARY = ['verenigingen/report/donation_summary/donation_summary.js', 'Donation Summary'];
	const AGREEMENTS = [
		'verenigingen/report/anbi_periodic_agreements/anbi_periodic_agreements.js',
		'ANBI Periodic Agreements'
	];

	test('Export for Belastingdienst opens data.file_url (was never opened)', () => {
		const message = env('export_belastingdienst_report.ok');
		const { ctx, found } = buttons(...SUMMARY, message);
		found['Export for Belastingdienst']();
		expect(ctx.opened).toEqual([message.data.file_url]);
	});

	test('Export for Belastingdienst failure shows error.message and opens nothing', () => {
		const { ctx, found } = buttons(...SUMMARY, env('export_belastingdienst_report.fail'));
		found['Export for Belastingdienst']();
		expect(ctx.opened).toEqual([]);
		expect(ctx.msgprints[0].message).toBe('Failed to export ANBI report');
	});

	test('Export Agreements opens data.file_url (was never opened)', () => {
		const message = env('export_agreements.ok');
		const { ctx, found } = buttons(...AGREEMENTS, message);
		found['Export Agreements']();
		expect(ctx.opened).toEqual([message.data.file_url]);
	});

	test('Export Agreements failure shows error.message and opens nothing', () => {
		const { ctx, found } = buttons(...AGREEMENTS, env('export_agreements.fail'));
		found['Export Agreements']();
		expect(ctx.opened).toEqual([]);
		expect(ctx.msgprints[0].message).toBe('Failed to export agreements');
	});

	test('Generate Tax Receipts success reports data.generated_count (control)', () => {
		const { ctx, found } = buttons(...AGREEMENTS, env('generate_tax_receipts.ok'));
		found['Generate Tax Receipts']();
		expect(ctx.msgprints[0]).toBe('0 tax receipts generated');
	});

	test('Generate Tax Receipts failure shows error.message, not "undefined tax receipts generated"', () => {
		const { ctx, found } = buttons(...AGREEMENTS, env('generate_tax_receipts.fail'));
		found['Generate Tax Receipts']();
		const shown = ctx.msgprints[0];
		expect(shown.message).toBe('Failed to generate tax receipts');
		expect(JSON.stringify(ctx.msgprints)).not.toContain('undefined tax receipts');
	});
});

/* ------------------------------------------------------------------ dues-coverage-manager.html */

describe('dues-coverage-manager.html get_coverage_data reader', () => {
	const REL = 'www/dues-coverage-manager.html';

	function load(message) {
		document.body.innerHTML = '';
		const alerts = [];
		const frappe = { ...answer(message), msgprint: (m) => alerts.push(m) };
		const script = pageScript(REL, 'get_coverage_data');
		const factory = new Function('frappe', 'document', `${script}\n;return loadCoverageData;`);
		return { run: factory(frappe, lazyDocument()), alerts };
	}

	test('failure shows error.message (was the generic fallback)', () => {
		const { run, alerts } = load(env('get_coverage_data.fail'));
		run();
		expect(alerts[0].message).toBe('Insufficient permissions to view member data');
		expect(alerts[0].indicator).toBe('red');
	});

	test('success renders without an error dialog (control)', () => {
		const { run, alerts } = load(env('get_coverage_data.ok'));
		run();
		expect(alerts).toEqual([]);
	});
});

/* ------------------------------------------------------------------ raw-HTML sinks: msgprint renders HTML */

describe('server failure text reaching frappe.msgprint is HTML-escaped', () => {
	const PAYLOAD = '<img src=x onerror=alert(1)><script>alert(2)</script>';
	const hostile = (key) => {
		const m = env(key);
		m.error.message = PAYLOAD;
		return m;
	};
	const safe = (shown) => {
		const text = typeof shown === 'string' ? shown : shown.message;
		expect(text).not.toContain('<img');
		expect(text).not.toContain('<script');
		expect(text).toContain('&lt;img');
	};
	const reportButtons = (rel, name, message) => {
		const ctx = loadDeskFile(rel, []);
		ctx.sandbox.frappe.call = (opts) => opts.callback({ message });
		const found = {};
		ctx.sandbox.frappe.query_reports[name].onload({
			page: { add_inner_button: (l, fn) => (found[l] = fn) },
			get_filter_values: () => ({}),
			refresh() {}
		});
		return { ctx, found };
	};
	const SUMMARY = ['verenigingen/report/donation_summary/donation_summary.js', 'Donation Summary'];
	const AGR = [
		'verenigingen/report/anbi_periodic_agreements/anbi_periodic_agreements.js',
		'ANBI Periodic Agreements'
	];

	test('donation_summary export', () => {
		const { ctx, found } = reportButtons(...SUMMARY, hostile('export_belastingdienst_report.fail'));
		found['Export for Belastingdienst']();
		safe(ctx.msgprints[0]);
	});
	test('anbi export agreements', () => {
		const { ctx, found } = reportButtons(...AGR, hostile('export_agreements.fail'));
		found['Export Agreements']();
		safe(ctx.msgprints[0]);
	});
	test('anbi generate tax receipts', () => {
		const { ctx, found } = reportButtons(...AGR, hostile('generate_tax_receipts.fail'));
		found['Generate Tax Receipts']();
		safe(ctx.msgprints[0]);
	});
	test('e_boekhouden review and fix', () => {
		const FILE = 'e_boekhouden/doctype/e_boekhouden_migration/e_boekhouden_migration.js';
		let ctx = loadDeskFile(FILE, ['check_account_types', 'fix_account_type_issues']);
		ctx.sandbox.frappe.call = (opts) => opts.callback({ message: hostile('review_account_types.fail') });
		ctx.fns.check_account_types({ doc: { company: 'X' } });
		safe(ctx.msgprints[0]);
		ctx = loadDeskFile(FILE, ['check_account_types', 'fix_account_type_issues']);
		ctx.sandbox.frappe.call = (opts) => opts.callback({ message: hostile('fix_account_type_issues.fail') });
		ctx.fns.fix_account_type_issues([{}]);
		safe(ctx.msgprints[0]);
	});
	test('dues-coverage-manager', () => {
		document.body.innerHTML = '';
		const shown = [];
		const frappe = { ...answer(hostile('get_coverage_data.fail')), msgprint: (m) => shown.push(m) };
		const script = pageScript('www/dues-coverage-manager.html', 'get_coverage_data');
		new Function('frappe', 'document', `${script}\n;return loadCoverageData;`)(frappe, lazyDocument())();
		safe(shown[0]);
	});
});
