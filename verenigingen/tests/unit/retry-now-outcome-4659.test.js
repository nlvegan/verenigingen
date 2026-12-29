/**
 * @fileoverview "Retry Now" on a SEPA Payment Retry must show what the server did (#4659).
 *
 * The shipped form script runs in a vm with the framework edge stubbed. `respond` follows frappe's
 * request.js: `callback` only on a 200, then `always` for every outcome, then `error`, which is
 * skipped for a deadlock, a query timeout and some 403s. The envelopes have the shape the real
 * endpoint returns (tests/payment/test_retry_now_outcome_4659.py checks that side).
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const APP = path.join(__dirname, '../..');
const FORM = 'verenigingen_payments/doctype/sepa_payment_retry/sepa_payment_retry.js';
const RETRIED = 'Payment retried: Direct Debit Batch DD-1 was created and submitted.';

const ok = (message) => ({ status: 200, body: { message } });
const notRetried = (code, message) => ok({ success: false, error: { message, code } });
const NO_ANSWER = [
	['a lost connection', { status: 0, body: { readyState: 0, status: 0, statusText: 'error' } }],
	['a 504 page', { status: 504, body: null }],
	['a malformed 200', { status: 200, unparsable: true, body: null }],
	['a 200 that reports nothing', ok(undefined)]
];

function pressRetryNow(response) {
	const screen = { alerts: [], messages: [] };
	const buttons = {};
	const calls = [];
	let handlers;
	const $chain = new Proxy(() => $chain, { get: (_t, key) => (key === 'length' ? 1 : () => $chain) });
	const ctx = {
		frappe: {
			provide: () => {},
			ui: { form: { on: (_dt, h) => (handlers = h) } },
			utils: {
				escape_html: (v) => String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
			},
			datetime: { str_to_user: (d) => d },
			confirm: (_message, yes) => yes(),
			show_alert: (a) => screen.alerts.push(a),
			msgprint: (m) => screen.messages.push(m),
			call: (opts) => calls.push(opts)
		},
		verenigingen: { utils: {} },
		__: (text, args) => text.replace(/\{(\d+)\}/g, (_m, i) => args[i]),
		$: $chain,
		DOMParser: window.DOMParser,
		Intl,
		console
	};
	ctx.window = ctx;
	vm.createContext(ctx);
	for (const file of ['public/js/utils/operation-result-helpers.js', FORM]) {
		vm.runInContext(fs.readFileSync(path.join(APP, file), 'utf8'), ctx);
	}
	const frm = {
		doc: { name: 'RETRY-1', status: 'Scheduled', next_retry_date: '2026-12-24', retry_count: 1 },
		page: { set_indicator: () => {} },
		dashboard: { add_section: () => {}, show: () => {} },
		is_new: () => false,
		add_custom_button: (label, fn) => {
			buttons[label] = fn;
			return $chain;
		},
		reload_doc: jest.fn()
	};
	handlers.refresh(frm);
	buttons['Retry Now']();

	const [opts] = calls;
	expect(opts.args).toEqual({ retry_record: 'RETRY-1' });
	const answered = response.status === 200 && !response.unparsable;
	if (answered) opts.callback?.(response.body);
	opts.always?.(response.body);
	if (!answered && !response.skipsError) opts.error?.(response.body);
	return { ...screen, frm };
}

describe('Retry Now (#4659)', () => {
	test('a retry that was really made is the only green outcome', () => {
		const { alerts, messages, frm } = pressRetryNow(
			ok({ success: true, data: { batch: 'DD-1', sepa_file_generated: true }, meta: { message: RETRIED } })
		);
		expect(alerts).toEqual([{ message: RETRIED, indicator: 'green' }]);
		expect(messages).toEqual([]);
		expect(frm.reload_doc).toHaveBeenCalledTimes(1);
	});

	test('the batch name in the green message is shown as text, not as markup', () => {
		const { alerts } = pressRetryNow(
			ok({
				success: true,
				data: { sepa_file_generated: true },
				meta: { message: 'Direct Debit Batch <img src=x> was submitted.' }
			})
		);
		expect(alerts).toEqual([
			{ message: 'Direct Debit Batch &lt;img src=x&gt; was submitted.', indicator: 'green' }
		]);
	});

	// The invoice is then stuck in a submitted batch that collects nothing: a toast is not enough (#4742).
	test.each([
		['says the file is missing', { batch: 'DD-1', sepa_file_generated: false }],
		['does not say whether there is a file', { batch: 'DD-1' }]
	])('a retry stays on screen in orange when the server %s', (_label, data) => {
		const { alerts, messages, frm } = pressRetryNow(
			ok({ success: true, data, meta: { message: 'Batch <b>DD-1</b> has no SEPA file.' } })
		);
		expect(alerts).toEqual([]);
		expect(messages).toEqual([
			{
				title: 'Payment retried, but not collected yet',
				message: 'Batch &lt;b&gt;DD-1&lt;/b&gt; has no SEPA file.',
				indicator: 'orange'
			}
		]);
		expect(frm.reload_doc).toHaveBeenCalledTimes(1);
	});

	test.each([
		['RETRY_NOT_DUE', 'blue'],
		['RETRY_ALREADY_PROCESSED_TODAY', 'blue'],
		['RETRY_NOT_SCHEDULED', 'blue'],
		['RETRY_DEFERRED', 'orange'],
		['RETRY_INVOICE_IN_OPEN_BATCH', 'orange'],
		['RETRY_MEMBER_TERMINATED', 'red'],
		['RETRY_NO_MANDATE', 'red'],
		['RETRY_AMBIGUOUS_MANDATE', 'red'],
		['RETRY_ERROR_NO_BATCH', 'red'],
		['RETRY_ERROR_DRAFT_BATCH', 'red'],
		['RETRY_ERROR_BATCH_SUBMITTED', 'red']
	])('%s shows the text of the server in %s', (code, indicator) => {
		const { alerts, messages, frm } = pressRetryNow(notRetried(code, `text of ${code} 1 < 2`));
		expect(alerts).toEqual([]);
		expect(messages).toEqual([{ title: 'Payment not retried', message: `text of ${code} 1 &lt; 2`, indicator }]);
		expect(frm.reload_doc).toHaveBeenCalledTimes(1);
	});

	test.each([
		[
			'a refusal',
			{
				status: 403,
				body: {
					exc_type: 'PermissionError',
					_server_messages: '["{\\"message\\": \\"Access <b>denied</b>\\"}"]'
				}
			},
			'Access denied'
		],
		[
			'a frappe permission error',
			{ status: 403, body: { exc_type: 'PermissionError', _error_message: 'No permission' } },
			'No permission'
		],
		[
			'a deadlock, for which frappe skips `error`',
			{ status: 508, skipsError: true, body: { exc_type: 'QueryDeadlockError' } },
			'Unknown error'
		]
	])('%s is shown as failed, with the reason', (_label, response, reason) => {
		const { alerts, messages, frm } = pressRetryNow(response);
		expect(alerts).toEqual([]);
		expect(messages).toHaveLength(1);
		expect(messages[0]).toMatchObject({ title: 'Payment retry failed', indicator: 'red' });
		expect(messages[0].message).toContain(reason);
		expect(messages[0].message).toContain('Check this record');
		expect(frm.reload_doc).toHaveBeenCalledTimes(1);
	});

	test.each(NO_ANSWER)('%s is shown as not confirmed, not as failed or done', (_label, response) => {
		const { alerts, messages, frm } = pressRetryNow(response);
		expect(alerts).toEqual([]);
		expect(messages).toHaveLength(1);
		expect(messages[0]).toMatchObject({ title: 'Payment retry not confirmed', indicator: 'orange' });
		expect(messages[0].message).toContain('may have been carried out');
		expect(frm.reload_doc).toHaveBeenCalledTimes(1);
	});
});
