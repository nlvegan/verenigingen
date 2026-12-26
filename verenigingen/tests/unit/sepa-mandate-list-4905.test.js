/* eslint-env jest */
/**
 * The button on the SEPA Mandate list that confirms ended mandates (#4905): it shows what it will do and
 * confirms exactly the mandates that were shown. It runs the real files in a vm; the browser is faked.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const APP = path.resolve(__dirname, '..', '..');
const HELPERS = 'public/js/utils/operation-result-helpers.js';
const LIST = 'verenigingen_payments/doctype/sepa_mandate/sepa_mandate_list.js';
const API = 'verenigingen.verenigingen_payments.api.sepa_mandate_expiry';

const ROWS = [
	{ name: 'M1', mandate_id: 'A-1', holder: '<b>Eve</b>', expiry_date: '2026-01-31', has_other: false },
	{ name: 'M2', mandate_id: 'A-2', holder: 'Bob', expiry_date: '2026-02-28', has_other: true }
];

function openList({ canWrite = true, roles = ['Verenigingen Staff'], answers = {} } = {}) {
	const seen = { menu: {}, calls: [], messages: [], alerts: [], confirms: [], refreshed: 0 };
	const sandbox = {
		window: {},
		verenigingen: { utils: {} },
		__: (text, args = []) => text.replace(/\{(\d+)\}/g, (_m, i) => args[i]),
		frappe: {
			provide() {},
			listview_settings: {},
			model: { can_write: (doctype) => canWrite && doctype === 'SEPA Mandate' },
			user: { has_role: (role) => roles.includes(role) },
			datetime: { str_to_user: (date) => `user:${date}` },
			msgprint: (message) => seen.messages.push(message),
			show_alert: (alert) => seen.alerts.push(alert),
			confirm: (message, yes) => seen.confirms.push({ message, yes }),
			call(options) {
				seen.calls.push(options);
				options.callback({ message: answers[options.method.split('.').pop()] });
			}
		}
	};
	vm.createContext(sandbox);
	[HELPERS, LIST].forEach((file) => vm.runInContext(fs.readFileSync(path.join(APP, file), 'utf8'), sandbox));
	sandbox.frappe.listview_settings['SEPA Mandate'].onload({
		page: { add_menu_item: (label, action) => (seen.menu[label] = action) },
		refresh: () => seen.refreshed++
	});
	return seen;
}

const LABEL = 'Expire Ended Mandates';
const ok = (data) => ({ success: true, data });
const failed = { success: false, error: { message: 'Not <i>you</i>' } };

describe('SEPA Mandate list, #4905', () => {
	it('has the button only for staff who may change mandates', () => {
		expect(Object.keys(openList().menu)).toEqual([LABEL]);
		expect(openList({ canWrite: false }).menu).toEqual({});
		expect(openList({ roles: ['Verenigingen Member'] }).menu).toEqual({});
	});

	it('shows the mandates first and confirms exactly those', () => {
		const answers = {
			get_mandates_to_expire: ok({ mandates: ROWS }),
			confirm_mandates_to_expire: ok({ confirmed: 2, left_out: [] })
		};
		const seen = openList({ answers });
		seen.menu[LABEL]();
		expect(seen.calls.map((call) => call.method)).toEqual([`${API}.get_mandates_to_expire`]);
		const { message, yes } = seen.confirms[0];
		expect(message).toContain('Set these 2 mandates to Expired? This cannot be undone.');
		expect(message).toContain('&lt;b&gt;Eve&lt;/b&gt;: A-1, ended on user:2026-01-31 (no other mandate)');
		expect(message).toContain('Bob: A-2, ended on user:2026-02-28 (there is another mandate)');
		yes();
		expect(seen.calls[1].method).toBe(`${API}.confirm_mandates_to_expire`);
		expect(JSON.parse(JSON.stringify(seen.calls[1].args))).toEqual({
			mandates: [
				{ name: 'M1', expiry_date: '2026-01-31' },
				{ name: 'M2', expiry_date: '2026-02-28' }
			]
		});
		expect(seen.messages).toEqual([]);
		expect(seen.alerts[0].message).toBe('2 mandates are being set to Expired.');
		expect(seen.refreshed).toBe(1);
	});

	it('names the mandates that were left out, with the reason (#4927)', () => {
		const answers = {
			get_mandates_to_expire: ok({ mandates: ROWS }),
			confirm_mandates_to_expire: ok({ confirmed: 1, left_out: [{ name: 'M1', reason: 'its <i>date</i>' }] })
		};
		const seen = openList({ answers });
		seen.menu[LABEL]();
		seen.confirms[0].yes();
		expect(seen.alerts[0].message).toBe('1 mandates are being set to Expired.');
		expect(seen.messages).toHaveLength(1);
		expect(seen.messages[0]).toContain('These mandates were left out:');
		expect(seen.messages[0]).toContain('&lt;b&gt;Eve&lt;/b&gt;: A-1, its &lt;i&gt;date&lt;/i&gt;');
		expect(seen.messages[0]).not.toContain('Bob');
	});

	it('says so when nothing is waiting', () => {
		const seen = openList({ answers: { get_mandates_to_expire: ok({ mandates: [] }) } });
		seen.menu[LABEL]();
		expect(seen.messages[0]).toContain('No mandate is waiting');
		expect(seen.confirms).toEqual([]);
	});

	it('shows a refusal by the server, and does not call it done', () => {
		const first = openList({ answers: { get_mandates_to_expire: failed } });
		first.menu[LABEL]();
		expect(first.messages).toEqual(['Not &lt;i&gt;you&lt;/i&gt;']);
		const second = openList({
			answers: { get_mandates_to_expire: ok({ mandates: ROWS }), confirm_mandates_to_expire: failed }
		});
		second.menu[LABEL]();
		second.confirms[0].yes();
		expect(second.messages).toEqual(['Not &lt;i&gt;you&lt;/i&gt;']);
		expect(second.alerts).toEqual([]);
	});

	it('has the name that the message to staff uses', () => {
		const service = fs.readFileSync(
			path.join(APP, 'verenigingen_payments/services/sepa_mandate_expiry_service.py'),
			'utf8'
		);
		expect(service).toContain(`CONFIRM_LABEL = "${LABEL}"`);
	});
});
