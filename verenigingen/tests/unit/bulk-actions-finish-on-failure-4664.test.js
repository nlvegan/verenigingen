/**
 * @fileoverview Bulk "Execute All" (termination requests) and "Validate Mandates" (Direct Debit
 * Batch) must finish their UI when some of the calls fail (#4664).
 *
 * The shipped files run in a vm with the framework edge stubbed. `respond` follows the order of
 * frappe's request.js: `callback` only on a 200, then the server messages REPLACE the open message
 * dialog, then `always`, then `error` -- and `error` is not called at all for a deadlock, a query
 * timeout or some 403s. Counting in `callback` + `error` is therefore not enough.
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const APP = path.join(__dirname, '../..');
const TERMINATION_LIST = 'verenigingen/doctype/membership_termination_request/membership_termination_request_list.js';
const BATCH_FORM = 'verenigingen_payments/doctype/direct_debit_batch/direct_debit_batch.js';

const ok = (message, serverMessage) => ({
	status: 200,
	body: { message, _server_messages: serverMessage && JSON.stringify([JSON.stringify({ message: serverMessage })]) }
});
// frappe always sets exc_type on an error answer; `exception` only when tracebacks are allowed.
const refused = (text) => ({
	status: 417,
	body: { exc_type: 'ValidationError', _server_messages: JSON.stringify([JSON.stringify({ message: text })]) }
});
const notPermitted = (text) => ({
	status: 403,
	body: { exc_type: 'PermissionError', exception: 'frappe.exceptions.PermissionError', _error_message: text }
});
const deadlock = () => ({
	status: 508,
	skipsError: true,
	body: { exc_type: 'QueryDeadlockError', exception: 'x.QueryDeadlockError: deadlock' }
});
// No parsable answer: `always` gets the jqXHR itself when there is no response text, else null.
const connectionLost = () => ({
	status: 0,
	body: { readyState: 0, status: 0, statusText: 'error', getResponseHeader: () => null }
});
const unparsable = (status) => () => ({ status, unparsable: true, body: null });

function loadShippedFile(relativePath) {
	const screen = { messages: [], alerts: [], progress: null, dialogs: [], counts: {} };
	const calls = [];
	const formHandlers = {};
	const helpers = { utils: {} };

	class Dialog {
		constructor(config) {
			Object.assign(this, config);
			this.open = false;
			screen.dialogs.push(this);
		}

		show() {
			this.open = true;
		}

		hide() {
			this.open = false;
		}
	}

	const found = (selector) => ({ on: () => {}, text: (value) => (screen.counts[selector] = value) });
	const $chain = new Proxy(() => {}, {
		get: (_target, key) => (key === 'find' ? found : () => $chain),
		apply: () => $chain
	});
	const ctx = {
		frappe: {
			provide: () => {},
			listview_settings: {},
			ui: { Dialog, form: { on: (dt, h) => (formHandlers[dt] = h) } },
			utils: {
				escape_html: (v) => String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
			},
			model: { set_value: (_dt, name, field, value) => (ctx.rows[name][field] = value) },
			msgprint: (m) => screen.messages.push(m),
			show_alert: (m) => screen.alerts.push(m),
			show_progress: (_title, count, total) => (screen.progress = `${count}/${total}`),
			hide_progress: () => (screen.progress = null),
			call: (opts) => calls.push(opts)
		},
		__: (text, args) => text.replace(/\{(\d+)\}/g, (_m, i) => args[i]),
		$: $chain,
		verenigingen: helpers,
		DOMParser: window.DOMParser,
		console,
		rows: {}
	};
	ctx.window = ctx;
	vm.createContext(ctx);
	for (const file of ['public/js/utils/operation-result-helpers.js', relativePath]) {
		vm.runInContext(fs.readFileSync(path.join(APP, file), 'utf8'), ctx);
	}

	function respond(opts, response) {
		if (response.status === 200 && !response.unparsable) opts.callback?.(response.body);
		if (response.body?._server_messages) screen.messages = ['server message'];
		opts.always?.(response.body);
		if ((response.status !== 200 || response.unparsable) && !response.skipsError) opts.error?.(response.body);
	}

	return { ctx, screen, calls, formHandlers, respond };
}

function summaryOf(screen) {
	return screen.messages.filter((m) => m.message && /done/.test(m.message)).map((m) => m.message);
}

function runExecuteAll(responses, names = responses.map((_r, i) => `TERM-${i + 1}`)) {
	const page = loadShippedFile(TERMINATION_LIST);
	const menu = {};
	const listview = {
		page: { add_menu_item: (label, fn) => (menu[label] = fn) },
		get_checked_items: () => names.map((name) => ({ name, status: 'Approved' })),
		refresh: jest.fn()
	};
	page.ctx.frappe.listview_settings['Membership Termination Request'].onload(listview);
	menu['Bulk Process Terminations']();
	const [dialog] = page.screen.dialogs;
	dialog.primary_action({ confirm_bulk_process: 1 });
	const executions = [...page.calls];
	expect(executions.map((c) => c.args.request_name)).toEqual(names);
	return { ...page, listview, dialog, answer: (i) => page.respond(executions[i], responses[i]) };
}

function runValidateMandates(responses, names = responses.map((_r, i) => `SINV-${i + 1}`)) {
	const page = loadShippedFile(BATCH_FORM);
	const buttons = {};
	const invoices = responses.map((_r, i) => ({ doctype: 'Row', name: `row${i + 1}`, invoice: names[i] }));
	invoices.forEach((row) => (page.ctx.rows[row.name] = row));
	const frm = new Proxy(
		{
			doc: { name: 'DD-1', docstatus: 0, status: 'Draft', invoices },
			fields_dict: { invoices: { wrapper: {} } },
			is_new: () => false,
			refresh_field: jest.fn(),
			dashboard: { set_headline_alert: jest.fn() },
			add_custom_button: (label, fn) => {
				buttons[label] = fn;
				return page.ctx.$;
			}
		},
		{ get: (target, key) => (key in target ? target[key] : page.ctx.$) }
	);
	page.formHandlers['Direct Debit Batch'].refresh(frm);
	page.calls.length = 0;
	frm.refresh_field.mockClear();
	frm.dashboard.set_headline_alert.mockClear();
	page.screen.counts = {};
	buttons['Validate Mandates']();
	const validations = [...page.calls];
	expect(validations.map((c) => c.args.invoice)).toEqual(invoices.map((row) => row.invoice));
	return { ...page, frm, invoices, answer: (i) => page.respond(validations[i], responses[i]) };
}

const FAILURES = [
	['a refusal', () => refused('Only approved requests'), 'Only approved requests'],
	['a deadlock, for which frappe skips `error`', deadlock, 'deadlock'],
	[
		'a frappe permission error',
		() => notPermitted('No permission on <strong>Member</strong> 1 < 2'),
		'No permission on Member 1 &lt; 2'
	]
];
const NO_ANSWER = [
	['a lost connection', connectionLost],
	['a 502 page', unparsable(502)],
	['a 504 page', unparsable(504)],
	['a malformed 200', unparsable(200)]
];

describe('Execute All on termination requests (#4664)', () => {
	const executed = () => ok({ status: 'Executed' }, 'Termination executed successfully');

	test.each(FAILURES)('finishes when the second of three calls ends in %s', (_label, failure, reason) => {
		const run = runExecuteAll([executed(), failure(), executed()]);
		run.answer(0);
		run.answer(1);
		expect(run.dialog.open).toBe(true);
		expect(run.listview.refresh).not.toHaveBeenCalled();
		run.answer(2);

		expect(summaryOf(run.screen)).toEqual([`2 done, 1 failed<br><br>TERM-2: ${reason}`]);
		expect(run.screen.alerts).toEqual([]);
		expect(run.listview.refresh).toHaveBeenCalledTimes(1);
		expect(run.dialog.open).toBe(false);
	});

	test.each(NO_ANSWER)('%s is reported as not confirmed, not as failed', (_label, noAnswer) => {
		const run = runExecuteAll([refused('no'), noAnswer(), executed()]);
		[0, 1, 2].forEach(run.answer);

		expect(summaryOf(run.screen)).toEqual([
			'1 done, 1 failed, 1 not confirmed<br><br>TERM-1: no<br>' +
				'TERM-2: No confirmation received. Check the record: it may have been executed.'
		]);
		expect(run.screen.alerts).toEqual([]);
		expect(run.listview.refresh).toHaveBeenCalledTimes(1);
		expect(run.dialog.open).toBe(false);
	});

	test('finishes when the failing call answers last', () => {
		const run = runExecuteAll([executed(), refused('no'), executed()]);
		[0, 2, 1].forEach(run.answer);

		expect(summaryOf(run.screen)).toEqual(['2 done, 1 failed<br><br>TERM-2: no']);
		expect(run.dialog.open).toBe(false);
	});

	test('escapes the record name and the server text', () => {
		const run = runExecuteAll([refused('1 < 2')], ['<b>X</b>']);
		run.answer(0);

		expect(summaryOf(run.screen)).toEqual(['0 done, 1 failed<br><br>&lt;b&gt;X&lt;/b&gt;: 1 &lt; 2']);
	});

	test('all succeeding: the same alert as before, and no failure summary', () => {
		const run = runExecuteAll([executed(), executed(), executed()]);
		[0, 1, 2].forEach(run.answer);

		expect(run.screen.alerts).toEqual([{ message: 'Processed 3 termination requests', indicator: 'green' }]);
		expect(summaryOf(run.screen)).toEqual([]);
		expect(run.listview.refresh).toHaveBeenCalledTimes(1);
		expect(run.dialog.open).toBe(false);
	});
});

describe('Validate Mandates on a Direct Debit Batch (#4664)', () => {
	const valid = () => ok({ valid: true, iban: 'NL01', bic: 'B', mandate_reference: 'MR' });

	test.each(FAILURES)('finishes when the second of three calls ends in %s', (_label, failure, reason) => {
		const run = runValidateMandates([valid(), failure(), valid()]);
		run.answer(0);
		run.answer(1);
		expect(run.screen.progress).toBe('2/3');
		expect(run.frm.refresh_field).not.toHaveBeenCalled();
		run.answer(2);

		expect(run.screen.progress).toBeNull();
		expect(run.frm.refresh_field).toHaveBeenCalledWith('invoices');
		expect(summaryOf(run.screen)).toEqual([`2 done, 1 failed<br><br>SINV-2: ${reason}`]);
		expect(run.invoices.map((row) => row.mandate_reference)).toEqual(['MR', undefined, 'MR']);
		// The batch summary and the filter counts are redrawn from the validated rows.
		expect(run.frm.dashboard.set_headline_alert).toHaveBeenCalledTimes(1);
		expect(run.frm.dashboard.set_headline_alert.mock.calls[0][0]).toContain('<div class="stat-value">2</div>');
		expect(run.screen.counts).toEqual({ '.ready-count': 2, '.issue-count': 1, '.processed-count': 0 });
	});

	test.each(NO_ANSWER)('finishes when the second of three calls ends in %s', (_label, noAnswer) => {
		const run = runValidateMandates([valid(), noAnswer(), valid()]);
		[0, 1, 2].forEach(run.answer);

		expect(run.screen.progress).toBeNull();
		expect(summaryOf(run.screen)).toEqual(['2 done, 1 failed<br><br>SINV-2: Unknown error']);
	});

	test('escapes the invoice name and the server text', () => {
		const run = runValidateMandates([refused('1 < 2')], ['<b>X</b>']);
		run.answer(0);

		expect(summaryOf(run.screen)).toEqual(['0 done, 1 failed<br><br>&lt;b&gt;X&lt;/b&gt;: 1 &lt; 2']);
	});

	test('all answered, one without a mandate: no failure summary, the row carries the reason', () => {
		const run = runValidateMandates([valid(), ok({ valid: false, error: 'No active SEPA mandate' }), valid()]);
		[0, 1, 2].forEach(run.answer);

		expect(run.screen.progress).toBeNull();
		expect(run.frm.refresh_field).toHaveBeenCalledWith('invoices');
		expect(run.screen.messages).toEqual([]);
		expect(run.invoices[1]).toMatchObject({ status: 'Invalid', result_message: 'No active SEPA mandate' });
	});
});
