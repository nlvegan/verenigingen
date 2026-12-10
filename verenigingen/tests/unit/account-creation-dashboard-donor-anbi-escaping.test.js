/**
 * @fileoverview account_creation_dashboard.js and donor.js must not turn server/donor text into
 * markup or script (issue #2586, same class as 61c08089b).
 *
 * Both shipped files are evaluated in a vm with the framework edge stubbed (what is stubbed is
 * listed per describe block). The HTML each sink receives is PARSED by jsdom, never
 * substring-matched, and inline handler text is executed the way a browser would.
 */

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = path.join(__dirname, '../..');
const PAYLOAD = '"\'><img src=x onerror=alert(1)>';
// Breaks out of a single-quoted JS string inside an inline handler.
const BREAKOUT = "x');globalThis.__pwned=1;('";
// The ANBI button's argument went through encodeURIComponent, which leaves ' ( ) - and letters
// alone and turns ; = space into %XX. This payload therefore survives encoding and is still valid
// JS: f('..x'-alert(1)-'..'): the argument is a subtraction whose middle operand is a call, so
// alert(1) runs while the argument is evaluated (the later JSON.parse of "NaN" throws too late).
const ANBI_BREAKOUT = "x'-alert(1)-'";

const ESCAPE_MAP = {
	'&': '&amp;',
	'<': '&lt;',
	'>': '&gt;',
	'"': '&quot;',
	"'": '&#39;',
	'`': '&#x60;',
	'=': '&#x3D;'
};
// Verbatim shape of frappe.utils.escape_html
const escapeHtmlStub = (t) => (t == null ? '' : String(t).replace(/[&<>"'`=]/g, (c) => ESCAPE_MAP[c] || c));

function parse(html) {
	const box = document.createElement('div');
	box.innerHTML = html;
	return box;
}

function injected(box) {
	return { img: !!box.querySelector('img'), onerror: !!box.querySelector('[onerror]') };
}
const CLEAN = { img: false, onerror: false };

// Run an inline handler attribute exactly as the browser compiles it: attribute text is code.
function runHandler(ctx, el) {
	vm.runInContext(`(function () { ${el.getAttribute('onclick')} })`, ctx).call(el);
}

describe('account_creation_dashboard.js', () => {
	const SRC = fs.readFileSync(
		path.join(ROOT, 'verenigingen/page/account_creation_dashboard/account_creation_dashboard.js'),
		'utf8'
	);
	let ctx;
	let calls;

	// Stubbed: frappe (pages/call/confirm/msgprint/prompt/show_alert/utils.escape_html), $ (inert
	// recorder), moment. The page's own functions run for real.
	function load() {
		calls = { msgprint: [], call: [], confirm: [] };
		const noop = () => {};
		const jq = () => ({ html: noop, text: noop, find: () => jq(), appendTo: noop });
		const sandbox = {
			globalThis: null,
			console,
			setInterval: noop,
			moment: () => ({ fromNow: () => 'now' }),
			$: Object.assign(() => jq(), {}),
			frappe: {
				pages: { account_creation_dashboard: {} },
				utils: { escape_html: escapeHtmlStub },
				msgprint: (m) => calls.msgprint.push(m),
				confirm: (m, fn) => {
					calls.confirm.push(m);
					fn();
				},
				call: (o) => calls.call.push(o),
				show_alert: noop,
				prompt: noop,
				datetime: { add_days: noop, nowdate: noop }
			}
		};
		sandbox.globalThis = sandbox;
		ctx = vm.createContext(sandbox);
		vm.runInContext(SRC, ctx);
	}

	const request = (over) => ({
		name: 'ACR-Member-2026-12-04-abcd1234',
		request_type: 'Member',
		email: 'a@example.org',
		full_name: 'A B',
		status: 'Failed',
		pipeline_stage: 'x',
		retry_count: 1,
		creation: '2026-12-04 10:00:00',
		...over
	});

	function render(reqs) {
		let out = '';
		ctx.render_requests_table(reqs, { html: (h) => (out = h) });
		return parse(out);
	}

	beforeEach(load);

	test('applicant-controlled and server text render as text in the table', () => {
		const box = render([
			request({
				name: PAYLOAD,
				request_type: PAYLOAD,
				email: PAYLOAD,
				full_name: PAYLOAD,
				pipeline_stage: PAYLOAD,
				retry_count: PAYLOAD,
				creation: PAYLOAD
			})
		]);
		expect(injected(box)).toEqual(CLEAN);
		// Control: the payload is still shown, as text, in the cells that carry it.
		const cells = [...box.querySelectorAll('td')].map((td) => td.textContent);
		expect(cells.filter((t) => t.includes(PAYLOAD)).length).toBeGreaterThanOrEqual(4);
		// the title attribute round-trips verbatim (attribute context)
		expect(box.querySelector('td[title]').getAttribute('title')).toBe(PAYLOAD);
	});

	test('the request link carries the name URL-encoded', () => {
		const box = render([request({ name: PAYLOAD })]);
		expect(box.querySelector('a').getAttribute('href')).toBe(
			`/app/account-creation-request/${encodeURIComponent(PAYLOAD)}`
		);
	});

	test('an odd status cannot inject through the class attribute', () => {
		const box = render([request({ status: 'x"/onmouseover="alert(1)' })]);
		expect(box.querySelector('[onmouseover]')).toBeNull();
	});

	test.each([
		['Failed', 'retry_request'],
		['Requested', 'queue_request'],
		['Processing', 'cancel_request']
	])('a request name with a quote cannot break out of the %s handler', (status, fn) => {
		const box = render([request({ name: BREAKOUT, status })]);
		const button = [...box.querySelectorAll('button')].find((b) => (b.getAttribute('onclick') || '').includes(fn));
		expect(button).toBeDefined();
		runHandler(ctx, button);
		expect(ctx.__pwned).toBeUndefined();
		// Control: the handler really ran and got the name verbatim (confirm/call/prompt reached).
		if (fn === 'retry_request') expect(calls.confirm.length).toBe(1);
		if (fn === 'queue_request') expect(calls.call[0].args.request_name).toBe(BREAKOUT);
	});

	test('retry handler passes the name verbatim', () => {
		const box = render([request({ name: BREAKOUT })]);
		runHandler(ctx, box.querySelector('button'));
		expect(calls.call[0].args.request_name).toBe(BREAKOUT);
	});

	test('a retry error shown through msgprint is escaped', () => {
		ctx.retry_request('ACR-1');
		calls.call[0].callback({ message: { success: false, error: PAYLOAD } });
		expect(calls.msgprint).toHaveLength(1);
		const box = parse(calls.msgprint[0]);
		expect(injected(box)).toEqual(CLEAN);
		expect(box.textContent).toContain(PAYLOAD);
	});
});

describe('donor.js show_anbi_report', () => {
	const SRC = fs.readFileSync(path.join(ROOT, 'verenigingen/doctype/donor/donor.js'), 'utf8');
	const HELPERS_SRC = fs.readFileSync(path.join(ROOT, 'public/js/utils/operation-result-helpers.js'), 'utf8');
	let ctx;
	let shown;
	let clicks;
	let alerts;

	// Stubbed: frappe (ui.form.on, msgprint capturing the message and returning a dialog whose
	// $wrapper.find().on() records click handlers, datetime, utils), window, document/URL/Blob for the
	// CSV download. show_anbi_report and download_anbi_report run for real.
	function load() {
		shown = null;
		clicks = [];
		alerts = [];
		const sandbox = {
			console,
			__: (s) => s,
			window: {},
			alert: () => alerts.push(1),
			Blob: function Blob(parts) {
				this.parts = parts;
			},
			URL: { createObjectURL: () => 'blob:x' },
			document: { createElement: () => ({ click() {} }) },
			frappe: {
				provide: (ns) => {
					let obj = sandbox;
					ns.split('.').forEach((part) => {
						obj[part] = obj[part] || {};
						obj = obj[part];
					});
					return obj;
				},
				ui: { form: { on: () => {} } },
				utils: { escape_html: escapeHtmlStub },
				datetime: { str_to_user: (s) => s },
				msgprint: (o) => {
					shown = o;
					const wrap = {
						find: (sel) => ({
							on: (evt, fn) => {
								clicks.push({ sel, evt, fn });
								return wrap;
							}
						})
					};
					return { $wrapper: wrap };
				}
			}
		};
		sandbox.globalThis = sandbox;
		ctx = vm.createContext(sandbox);
		// the shared CSV cell helper donor.js calls (loaded globally in the desk)
		vm.runInContext(HELPERS_SRC, ctx);
		vm.runInContext(SRC, ctx);
	}

	const report = (donorName) => ({
		report_date: '2026-12-04',
		period: { from: '2026-01-01', to: '2026-12-31' },
		summary: { total_donations: 1, total_amount: 10, includes_tax_ids: false },
		donations: [
			{
				donation_id: 'D-1',
				date: '2026-02-02',
				amount: 10,
				donor_name: donorName,
				donor_type: 'Individual',
				purpose: 'x'
			}
		]
	});

	beforeEach(load);

	test('a donor name with a quote cannot run script from the download button', () => {
		ctx.show_anbi_report(report(ANBI_BREAKOUT));
		const box = parse(shown.message);
		const button = box.querySelector('button');
		expect(button).not.toBeNull();
		// Whatever wiring is used, clicking must not execute attacker code.
		const inline = button.getAttribute('onclick');
		if (inline) {
			// a browser resolves the handler's bare name against window
			ctx.download_anbi_report = ctx.window.download_anbi_report;
			try {
				vm.runInContext(inline, ctx);
			} catch (e) {
				// a SyntaxError/ReferenceError is fine; running attacker code is not
			}
		} else {
			expect(clicks).toHaveLength(1);
			clicks[0].fn();
		}
		expect(alerts).toHaveLength(0);
	});

	test('the download still produces the report (control)', () => {
		ctx.show_anbi_report(report(ANBI_BREAKOUT));
		expect(clicks).toHaveLength(1);
		let created;
		ctx.Blob = function Blob(parts) {
			created = parts[0];
		};
		clicks[0].fn();
		expect(created).toContain(ANBI_BREAKOUT);
	});
	// Minimal RFC 4180 parser: quoted fields, "" as an escaped quote.
	function parseCsv(text) {
		const rows = [];
		let row = [];
		let field = '';
		let quoted = false;
		for (let i = 0; i < text.length; i++) {
			const c = text[i];
			if (quoted) {
				if (c === '"' && text[i + 1] === '"') {
					field += '"';
					i++;
				} else if (c === '"') {
					quoted = false;
				} else {
					field += c;
				}
			} else if (c === '"' && field === '') {
				// RFC 4180: a quote opens a quoted field only as its first character. A quote
				// mid-field stays literal, as Excel reads it, so an apostrophe placed outside
				// the quotes ('"=x") is caught (review of #3829).
				quoted = true;
			} else if (c === ',') {
				row.push(field);
				field = '';
			} else if (c === '\n') {
				row.push(field);
				rows.push(row);
				row = [];
				field = '';
			} else {
				field += c;
			}
		}
		return rows;
	}

	function downloadedRows(rep) {
		let created;
		ctx.Blob = function Blob(parts) {
			created = parts[0];
		};
		ctx.show_anbi_report(rep);
		clicks[0].fn();
		return parseCsv(created);
	}

	describe('CSV body', () => {
		const donorCell = (rows) => rows[1][3];

		test('a formula-looking donor name is neutralised', () => {
			const rows = downloadedRows(report('=HYPERLINK("http://x","y")'));
			expect(rows[1]).toHaveLength(8);
			expect(donorCell(rows)).toBe('\'=HYPERLINK("http://x","y")');
		});

		test.each(['+1+1', '-2+3', '@SUM(A1)', '\tx', '\rx'])('leading %j is neutralised', (name) => {
			const rows = downloadedRows(report(name));
			expect(donorCell(rows)).toBe(`'${name}`);
		});

		test('an embedded quote cannot break the column structure', () => {
			const rows = downloadedRows(report('Jan "de Man", Jr'));
			expect(rows[1]).toHaveLength(8);
			expect(donorCell(rows)).toBe('Jan "de Man", Jr');
			expect(rows[1][7]).toBe('x');
		});

		test('an ordinary name is unchanged (control)', () => {
			const rows = downloadedRows(report('Jan de Man'));
			expect(rows[1]).toEqual(['D-1', '2026-02-02', '10', 'Jan de Man', 'Individual', '', '', 'x']);
		});

		test('the tax id column is neutralised too', () => {
			const rep = report('Jan');
			rep.summary.includes_tax_ids = true;
			rep.donations[0].bsn = '=1+1';
			const rows = downloadedRows(rep);
			expect(rows[1]).toHaveLength(9);
			expect(rows[1][8]).toBe("'=1+1");
		});
	});
});
