/* eslint-disable no-eval -- the shipped page scripts are plain browser JS; evaluating them is the only way to drive the real code. */
/**
 * @fileoverview schedule_maintenance.html, the SEPA mandate diagnostics page and the bulk
 * operations monitor must not turn server text into markup or script (issue #2586, siblings
 * of #2413).
 *
 * Like staff-pages-xss-escaping.test.js this drives the REAL shipped script with tainted API
 * data and PARSES the produced HTML. Inline `onclick="fn('${x}')"` needs more than escaping
 * (the browser decodes `&#39;` back to `'` before the handler runs), so the tests CLICK the
 * rendered buttons with a value that breaks out of a JS string and assert the injected
 * statement never runs and the handler receives the value verbatim.
 *
 * Only the framework edge is stubbed: `$` is a minimal stand-in that writes `.html()` into the
 * real jsdom DOM, and frappe.call / msgprint / confirm record what they are given.
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '../../..');
const PAYLOAD = '"\'><img src=x onerror=alert(1)>';
// Breaks out of a single-quoted JS string inside an inline handler.
const BREAKOUT = "x');window.__pwned=1;('";

function read(rel) {
	return fs.readFileSync(path.join(ROOT, rel), 'utf8');
}

/** The inline <script> containing `marker`, with Jinja neutralised (our own template, not a sanitiser). */
function pageScript(rel, marker) {
	const blocks = [...read(rel).matchAll(/<script\b[^>]*>([\s\S]*?)<\/script\b[^>]*>/gi)].map((m) => m[1]);
	const block = blocks.find((b) => b.includes(marker));
	if (!block) throw new Error(`no inline <script> containing ${marker} in ${rel}`);
	return block
		.replace(/\{#[\s\S]*?#\}/g, '')
		.replace(/\{\{\s*_\(\s*"([^"]*)"\s*\)\s*\}\}/g, '$1')
		.replace(/\{\{[^}]*\}\}/g, "''")
		.replace(/\{%[^%]*%\}/g, '');
}

/** Same escaping as frappe.utils.escape_html (frappe/public/js/frappe/utils/utils.js). */
function frappeEscapeHtml(txt) {
	return String(txt == null ? '' : txt)
		.replace(/&/g, '&amp;')
		.replace(/</g, '&lt;')
		.replace(/>/g, '&gt;')
		.replace(/"/g, '&quot;')
		.replace(/'/g, '&#39;');
}

/** `$(selector | element).html(str)` writes into the real DOM. */
function installJquery() {
	window.$ = (target) => {
		const el = typeof target === 'string' ? document.querySelector(target) : target;
		const api = {
			html: (h) => {
				if (el) el.innerHTML = h;
				return api;
			},
			text: (t) => {
				if (el) el.textContent = t;
				return api;
			},
			modal: () => api,
			show: () => api,
			hide: () => api,
			ready: (fn) => {
				fn();
				return api;
			}
		};
		return api;
	};
}

function injected(root = document.body) {
	return { img: !!root.querySelector('img'), onerror: !!root.querySelector('[onerror]') };
}
const CLEAN = { img: false, onerror: false };

beforeEach(() => {
	delete window.__pwned;
	window.frappe = {
		provide: (ns) => ns.split('.').reduce((o, k) => (o[k] = o[k] || {}), window),
		msgprint: jest.fn(),
		confirm: jest.fn(),
		show_alert: jest.fn(),
		show_progress: jest.fn(),
		hide_progress: jest.fn(),
		call: jest.fn(),
		utils: { escape_html: frappeEscapeHtml },
		datetime: { str_to_user: (s) => s },
		pages: {},
		ui: { make_app_page: ({ parent }) => ({ body: parent, add_inner_button: jest.fn(), add_button: jest.fn() }) }
	};
	window.__ = (s, args) => String(s).replace(/\{(\d+)\}/g, (_m, i) => (args || [])[i]);
	installJquery();
	window.eval(read('verenigingen/public/js/utils/operation-result-helpers.js'));
});

afterEach(() => {
	document.body.innerHTML = '';
});

describe('templates/pages/schedule_maintenance.html', () => {
	const REL = 'verenigingen/templates/pages/schedule_maintenance.html';

	function load() {
		const script = pageScript(REL, 'function createIssueSection');
		document.body.innerHTML =
			'<div id="issues-content"></div><div id="cleanup-confirmation-text"></div><div id="health-report"></div>';
		// The page auto-loads the report on ready; keep that out of the way.
		window.eval(script.replace('loadHealthReport();\n});', '});'));
	}

	test('the Clean Up button hands a title with a quote to the handler verbatim and runs no injected statement', () => {
		load();
		// A translated heading with an apostrophe (French "l'"), and a hostile one.
		for (const title of ["Références d'adhérents orphelins", BREAKOUT]) {
			document.getElementById('issues-content').innerHTML = window.createIssueSection(
				'orphaned_members',
				title,
				3,
				'danger',
				'desc'
			);
			window.confirmCleanup = jest.fn();
			document.querySelector('#issues-content button').click();
			expect(window.__pwned).toBeUndefined();
			expect(window.confirmCleanup).toHaveBeenCalledWith('orphaned_members', title, 3);
		}
	});

	test('the title and description render as text, not markup', () => {
		load();
		const html = window.createIssueSection('orphaned_members', PAYLOAD, 3, 'danger', PAYLOAD);
		const box = document.createElement('div');
		box.innerHTML = html;
		expect(injected(box)).toEqual(CLEAN);
		expect(box.querySelector('h6').textContent).toBe(PAYLOAD);
		expect(box.querySelector('p').textContent).toBe(PAYLOAD);
	});
});

describe('sepa_mandate_diagnostics.js', () => {
	const REL = 'verenigingen/verenigingen_payments/page/sepa_mandate_diagnostics/sepa_mandate_diagnostics.js';

	function load() {
		window.frappe.pages.sepa_mandate_diagnostics = {};
		window.eval(read(REL));
	}

	const member = (over = {}) => ({
		member_id: 'MEM-1',
		full_name: PAYLOAD,
		iban: PAYLOAD,
		bank_account_name: PAYLOAD,
		banking_status: 'has_banking_data',
		mandate_count: PAYLOAD,
		mandate_ids: PAYLOAD,
		mandate_name: PAYLOAD,
		mandate_reference: PAYLOAD,
		mandate_id: PAYLOAD,
		current_status: PAYLOAD,
		child_table_status: PAYLOAD,
		differences: PAYLOAD,
		current_count: PAYLOAD,
		member_iban: PAYLOAD,
		mandate_iban: PAYLOAD,
		member_account_holder: PAYLOAD,
		mandate_account_holder: PAYLOAD,
		mismatch_type: PAYLOAD,
		...over
	});
	const ISSUE_KEYS = [
		'sepa_selected_no_mandate',
		'missing_child_table_entries',
		'orphaned_child_table_entries',
		'outdated_child_table_data',
		'multiple_current_mandates',
		'mandate_member_data_mismatch'
	];
	// A mandate needs the member's consent, and Fix cannot choose between two bank accounts (#4858).
	const BY_HAND = ['sepa_selected_no_mandate', 'mandate_member_data_mismatch'];
	const data = (over = {}) => ({
		summary: { total_issues: 1, unique_members: 1, last_checked: '2026-01-01' },
		issues: Object.fromEntries(
			ISSUE_KEYS.map((key) => [
				key,
				{ title: PAYLOAD, description: PAYLOAD, severity: 'high', count: 1, members: [member(over)] }
			])
		)
	});

	function render(d) {
		load();
		const body = document.createElement('div');
		document.body.appendChild(body);
		window.render_diagnostics({ body }, d);
		return body;
	}

	test('every issue table renders tainted member and issue text as text, not markup', () => {
		const body = render(data());
		expect(injected(body)).toEqual(CLEAN);
		// Control: the payload is still shown (escaped), not dropped.
		expect(body.textContent).toContain(PAYLOAD);
	});

	test('an outdated row says what is wrong, in a table with a header for every cell (#4813)', () => {
		const body = render(data({ differences: 'Is Current: No, should be Yes' }));
		const table = body.querySelector('#outdated_child_table_data table');
		expect(table.querySelector('tbody').textContent).toContain('Is Current: No, should be Yes');
		expect(table.querySelectorAll('tbody td')).toHaveLength(table.querySelectorAll('thead th').length);
	});

	test('a tag-bearing member id is URL-encoded in the member link', () => {
		const body = render(data({ member_id: PAYLOAD }));
		const hrefs = [...body.querySelectorAll('a[href^="/app/member/"]')].map((a) => a.getAttribute('href'));
		expect(hrefs.length).toBeGreaterThan(0);
		for (const href of hrefs) expect(href).toBe(`/app/member/${encodeURIComponent(PAYLOAD)}`);
	});

	test.each(ISSUE_KEYS)('%s: every cell has a header', (key) => {
		const table = render(data()).querySelector(`#${key} table`);
		expect(table.querySelectorAll('tbody td')).toHaveLength(table.querySelectorAll('thead th').length);
	});

	test.each(['has_banking_data', 'missing_iban', 'missing_account_name'])(
		'a member without a mandate (%s) gets a link to the member, no button (#4858)',
		(banking_status) => {
			const table = render(data({ banking_status })).querySelector('#sepa_selected_no_mandate table');
			expect(table.querySelectorAll('button')).toHaveLength(0);
			expect(table.textContent).not.toContain('Create Mandate');
			expect(table.querySelector('td a.btn').getAttribute('href')).toBe('/app/member/MEM-1');
		}
	);

	test('a data mismatch shows the member, the mandate and both sides, and a link instead of Fix (#4858)', () => {
		const table = render(
			data({
				full_name: 'Jan Jansen',
				mandate_id: 'M-77',
				mismatch_type: 'iban_mismatch',
				member_iban: 'NL91ABNA0417164300',
				mandate_iban: 'NL39RABO0300065264',
				member_account_holder: 'J. Jansen',
				mandate_account_holder: 'P. Jansen'
			})
		).querySelector('#mandate_member_data_mismatch table');
		const cells = [...table.querySelectorAll('tbody td')].map((td) => td.textContent.trim());
		expect(cells).toEqual([
			'Jan Jansen',
			'M-77',
			'IBAN Mismatch',
			'NL91ABNA0417164300',
			'NL39RABO0300065264',
			'J. Jansen',
			'P. Jansen',
			'Edit Member'
		]);
		expect(table.querySelector('td a.btn').getAttribute('href')).toBe('/app/member/MEM-1');
	});

	test('the script can be loaded twice, as the desk does after a cache reset (#4858)', () => {
		const scripts = [read(REL), read(REL)].map((code) => new (require('vm').Script)(code));
		const page = require('vm').createContext({ frappe: { pages: { sepa_mandate_diagnostics: {} } } });
		expect(() => scripts.forEach((script) => script.runInContext(page))).not.toThrow();
	});

	test('Fix and Fix All are only offered where Fix can repair something (#4858)', () => {
		const body = render(data());
		for (const key of ISSUE_KEYS) {
			const fixable = BY_HAND.includes(key) ? 0 : 1;
			expect(body.querySelectorAll(`#${key} td button`)).toHaveLength(fixable);
			expect(body.querySelectorAll(`button[data-issue-key="${key}"]`)).toHaveLength(fixable);
		}
	});

	test('Fix buttons: a member id with a quote cannot run script and arrives verbatim', () => {
		const body = render(data({ member_id: BREAKOUT }));
		const buttons = [...body.querySelectorAll('td button')];
		expect(buttons).toHaveLength(ISSUE_KEYS.length - BY_HAND.length);
		window.frappe.call = jest.fn();
		buttons.forEach((b) => b.click());
		expect(window.__pwned).toBeUndefined();
		const sent = window.frappe.call.mock.calls.map(([o]) => o.args.member_id);
		expect(sent).toHaveLength(buttons.length);
		sent.forEach((id) => expect(id).toBe(BREAKOUT));
	});

	test('Fix All button hands the issue key to the handler without script execution', () => {
		const d = data();
		const key = "weird_key');window.__pwned=1;('";
		d.issues[key] = d.issues.missing_child_table_entries;
		const body = render(d);
		window.frappe.confirm = jest.fn((_m, yes) => yes());
		window.frappe.call = jest.fn();
		[...body.querySelectorAll('.frappe-card-body > button')].forEach((b) => b.click());
		expect(window.__pwned).toBeUndefined();
		const issueTypes = window.frappe.call.mock.calls.map(([o]) => o.args.issue_type);
		expect(issueTypes).toContain(key);
	});

	test('the fix-result alerts escape the member name and error text', () => {
		load();
		window.cur_page = { page: { body: document.createElement('div') } };
		// Only the fix call answers; the follow-up diagnostics reload is left unanswered.
		const answer = (message) =>
			jest.fn((o) => o.method.endsWith('fix_member_mandate_issues') && o.callback({ message }));
		window.frappe.call = answer({ success: true, member_name: PAYLOAD });
		window.fix_single_member('MEM-1');
		window.frappe.call = answer({ success: false, error: PAYLOAD });
		window.fix_single_member('MEM-1');
		for (const [opts] of window.frappe.show_alert.mock.calls) {
			const box = document.createElement('div');
			box.innerHTML = opts.message;
			expect(injected(box)).toEqual(CLEAN);
		}
		expect(window.frappe.show_alert.mock.calls.length).toBeGreaterThanOrEqual(2);
	});

	describe('the progress window (#4878)', () => {
		let open;

		beforeEach(() => {
			load();
			open = false;
			window.cur_page = { page: { body: document.createElement('div') } };
			window.frappe.show_progress = jest.fn(() => (open = true));
			window.frappe.hide_progress = jest.fn(() => (open = false));
			window.frappe.confirm = jest.fn((_m, yes) => yes());
		});

		const START = {
			Fix: () => window.fix_single_member('MEM-1'),
			'Fix All': () => window.fix_all_for_issue('missing_child_table_entries')
		};
		const alerts = () => window.frappe.show_alert.mock.calls.map(([opts]) => opts);

		// Like frappe.request: `always` runs after every request, `error` after most failed ones, and
		// `callback` only after an answer. Without an answer the reload that follows does nothing.
		const fail = (o) => {
			if (o.always) o.always(null);
			if (o.error) o.error();
		};
		// A second "Not permitted" returns before `error` (frappe/public/js/frappe/request.js, status 403).
		const failWithoutError = (o) => o.always && o.always(null);

		test.each(Object.keys(START))('%s: a server error closes it and shows an error', (name) => {
			window.frappe.call = jest.fn(fail);
			START[name]();
			expect(window.frappe.show_progress).toHaveBeenCalledTimes(1);
			expect(open).toBe(false);
			expect(alerts()).toHaveLength(1);
			expect(alerts()[0].indicator).toBe('red');
		});

		test.each(Object.keys(START))('%s: it closes when frappe does not call the error handler', (name) => {
			window.frappe.call = jest.fn(failWithoutError);
			START[name]();
			expect(open).toBe(false);
		});

		test.each(Object.keys(START))('%s: it stays open until there is an answer, and then closes', (name) => {
			let request;
			window.frappe.call = jest.fn((o) => (request = request || o));
			START[name]();
			expect(open).toBe(true);
			request.callback({ message: { success: 1, total: 1, failed: 0, errors: [], by_hand: [] } });
			if (request.always) request.always({});
			expect(open).toBe(false);
			expect(alerts().map((a) => a.indicator)).toEqual(['green']);
		});
	});

	describe('Fix All says what is left for a person (#4878)', () => {
		const result = (by_hand, failed = 0) => {
			load();
			window.cur_page = { page: { body: document.createElement('div') } };
			window.frappe.confirm = jest.fn((_m, yes) => yes());
			window.frappe.call = jest.fn(
				(o) =>
					o.method.endsWith('bulk_fix_mandate_issues') &&
					o.callback({ message: { success: 3, total: 3 + failed, failed, errors: [], by_hand } })
			);
			window.fix_all_for_issue('missing_child_table_entries');
			return window.frappe.show_alert.mock.calls[0][0];
		};
		const row = (member_name) => ({ member: 'MEM-1', member_name, issues: ['x'] });

		test('nothing left: green, and no word about it', () => {
			const alert = result([]);
			expect(alert.indicator).toBe('green');
			expect(alert.message).toBe('Fixed 3 of 3 members. 0 failures.');
		});

		test('it names who is left, and is not green', () => {
			const alert = result([row('Jan Jansen'), row('Piet Pieters')]);
			expect(alert.indicator).toBe('orange');
			expect(alert.message).toContain('2');
			expect(alert.message).toContain('Jan Jansen, Piet Pieters');
		});

		test('a long list is cut off, and says so', () => {
			const alert = result(Array.from({ length: 12 }, (_x, i) => row(`Lid${i}.`)));
			expect(alert.message).toContain('12');
			expect(alert.message).toContain('Lid9.');
			expect(alert.message).not.toContain('Lid10.');
			expect(alert.message).toContain('...');
		});

		test('the names are escaped', () => {
			const box = document.createElement('div');
			box.innerHTML = result([row(PAYLOAD)]).message;
			expect(injected(box)).toEqual(CLEAN);
			expect(box.textContent).toContain(PAYLOAD);
		});
	});
});

describe('bulk_operations_monitor.js', () => {
	const REL = 'verenigingen/verenigingen/page/bulk_operations_monitor/bulk_operations_monitor.js';
	let monitor;

	function load() {
		window.frappe.pages['bulk-operations-monitor'] = {};
		// A class declaration is local to eval; expose it so the test can build one.
		window.eval(`${read(REL)}\n;window.__BulkOperationsMonitor = BulkOperationsMonitor;`);
		document.body.innerHTML =
			'<div id="performance-metrics"></div><div id="queue-status"></div><div id="active-alerts"></div>' +
			'<div id="recent-operations"></div><div id="retry-queues"></div>';
		monitor = Object.create(window.__BulkOperationsMonitor.prototype);
		window.frappe.bulk_operations_monitor = monitor;
	}

	const operation = () => ({
		name: PAYLOAD,
		status: PAYLOAD,
		successful: PAYLOAD,
		records: PAYLOAD,
		progress_percentage: PAYLOAD,
		failed: PAYLOAD
	});
	const queue = (name) => ({
		tracker_name: name,
		operation_type: PAYLOAD,
		retry_queue_count: PAYLOAD,
		should_retry: true,
		age_hours: 1.5
	});

	test('performance error, alerts and recent operations render tainted text as text', () => {
		load();
		monitor.render_performance_metrics({ success: false, error: PAYLOAD });
		expect(injected()).toEqual(CLEAN);
		expect(document.getElementById('performance-metrics').textContent).toContain(PAYLOAD);

		monitor.render_performance_metrics({
			success: true,
			performance_metrics: { recent_operations: [operation()] },
			alerts: [{ type: PAYLOAD, severity: 'error', message: PAYLOAD }],
			queue_status: {}
		});
		expect(injected()).toEqual(CLEAN);
		expect(document.getElementById('active-alerts').textContent).toContain(PAYLOAD);
		expect(document.getElementById('recent-operations').textContent).toContain(PAYLOAD);
	});

	test('the retry table renders tainted text as text', () => {
		load();
		monitor.render_retry_queues([queue(PAYLOAD)]);
		expect(injected()).toEqual(CLEAN);
		expect(document.getElementById('retry-queues').textContent).toContain(PAYLOAD);
	});

	test('Retry Now: a tracker name with a quote cannot run script and arrives verbatim', () => {
		load();
		monitor.render_retry_queues([queue(BREAKOUT)]);
		monitor.retry_tracker = jest.fn();
		document.querySelector('#retry-queues button').click();
		expect(window.__pwned).toBeUndefined();
		expect(monitor.retry_tracker).toHaveBeenCalledWith(BREAKOUT);
	});

	test('the retry confirmation (a raw-HTML sink) escapes the tracker name', () => {
		load();
		monitor.retry_tracker(PAYLOAD);
		const [message] = window.frappe.confirm.mock.calls[0];
		const box = document.createElement('div');
		box.innerHTML = message;
		expect(injected(box)).toEqual(CLEAN);
		expect(box.textContent).toContain(PAYLOAD);
	});
});
