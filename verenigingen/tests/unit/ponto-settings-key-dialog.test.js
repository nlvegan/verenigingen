/**
 * @fileoverview Ponto Settings: the private-key dialog and the key buttons.
 *
 * The shipped ponto_settings.js is evaluated in a vm with the framework edge stubbed (form
 * registration, Dialog, confirm, msgprint, show_alert, the translation function). The handlers
 * themselves run for real. This does not replace a click-through in a browser.
 */

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = fs.readFileSync(
	path.join(__dirname, '../../verenigingen_payments/doctype/ponto_settings/ponto_settings.js'),
	'utf8'
);

function load({ confirmAnswer = true, onCall = () => {} } = {}) {
	const seen = { handlers: null, dialogs: [], confirms: [], msgprints: [], alerts: [] };
	const sandbox = {
		__: (s) => s,
		verenigingen: { suppressPasswordAutofill: () => {} },
		frappe: {
			ui: {
				form: {
					on: (doctype, handlers) => {
						if (doctype === 'Ponto Settings') seen.handlers = handlers;
					}
				},
				Dialog: class {
					constructor(config) {
						this.config = config;
						this.hidden = false;
						seen.dialogs.push(this);
					}
					show() {}
					hide() {
						this.hidden = true;
					}
				}
			},
			confirm: (message, onYes) => {
				seen.confirms.push(message);
				if (confirmAnswer) onYes();
			},
			msgprint: (m) => seen.msgprints.push(m),
			show_alert: (a) => seen.alerts.push(a),
			call: (opts) => onCall(opts),
			utils: {
				escape_html: (t) =>
					String(t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')
			}
		}
	};
	vm.runInNewContext(SRC, sandbox);
	return seen;
}

function makeForm({ mtls = 1, write = 1 } = {}) {
	const frm = {
		doc: { use_ibanity_mtls: mtls, ibanity_private_key: '', signature_private_key: '' },
		perm: [{ write }],
		is_new: () => true,
		buttons: [],
		values: {},
		dirtied: 0,
		add_custom_button(label, fn, group) {
			frm.buttons.push({ label, fn, group });
		},
		set_value(field, value) {
			frm.values[field] = value;
		},
		dirty() {
			frm.dirtied += 1;
		},
		refreshed: 0,
		refresh() {
			frm.refreshed += 1;
		},
		events: null
	};
	return frm;
}

function open(seen, frm, field = 'ibanity_private_key') {
	frm.events = seen.handlers;
	seen.handlers.open_private_key_dialog(frm, field, 'Set Private Key');
	return seen.dialogs[seen.dialogs.length - 1];
}

describe('ponto_settings.js private key dialog', () => {
	test('a PEM is set on the field and marks the form dirty', () => {
		const seen = load();
		const frm = makeForm();
		const dialog = open(seen, frm);
		dialog.config.primary_action({ pem: '  -----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----  ' });
		expect(frm.values.ibanity_private_key).toBe('-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----');
		expect(frm.dirtied).toBe(1);
		expect(dialog.hidden).toBe(true);
	});

	test('text that is not a PEM is refused and nothing is set', () => {
		const seen = load();
		const frm = makeForm();
		const dialog = open(seen, frm);
		dialog.config.primary_action({ pem: 'not a key' });
		expect(seen.msgprints).toHaveLength(1);
		expect(frm.values).toEqual({});
		expect(frm.dirtied).toBe(0);
		expect(dialog.hidden).toBe(false);
	});

	test('an empty submit clears the key only after the user confirms', () => {
		const seen = load({ confirmAnswer: true });
		const frm = makeForm();
		const dialog = open(seen, frm, 'signature_private_key');
		dialog.config.primary_action({ pem: '   ' });
		expect(seen.confirms).toHaveLength(1);
		expect(frm.values).toEqual({ signature_private_key: '' });
		expect(frm.dirtied).toBe(1);
	});

	test('an empty submit that is not confirmed changes nothing', () => {
		const seen = load({ confirmAnswer: false });
		const frm = makeForm();
		const dialog = open(seen, frm);
		dialog.config.primary_action({ pem: '' });
		expect(seen.confirms).toHaveLength(1);
		expect(frm.values).toEqual({});
		expect(frm.dirtied).toBe(0);
		expect(dialog.hidden).toBe(false);
	});
});

describe('ponto_settings.js key buttons', () => {
	test('shown with write permission and mTLS ticked', () => {
		const seen = load();
		const frm = makeForm({ mtls: 1, write: 1 });
		seen.handlers.refresh(frm);
		expect(frm.buttons.filter((b) => b.group === 'mTLS Keys')).toHaveLength(2);
	});

	test('not shown without write permission', () => {
		const seen = load();
		const frm = makeForm({ mtls: 1, write: 0 });
		seen.handlers.refresh(frm);
		expect(frm.buttons.filter((b) => b.group === 'mTLS Keys')).toHaveLength(0);
	});

	test('not shown while mTLS is unticked', () => {
		const seen = load();
		const frm = makeForm({ mtls: 0, write: 1 });
		seen.handlers.refresh(frm);
		expect(frm.buttons.filter((b) => b.group === 'mTLS Keys')).toHaveLength(0);
	});

	test('ticking mTLS re-renders the form so the buttons appear without a save', () => {
		const seen = load();
		const frm = makeForm();
		seen.handlers.use_ibanity_mtls(frm);
		expect(frm.refreshed).toBe(1);
	});
});

describe('ponto_settings.js authorization status', () => {
	function statusHtml(message) {
		let html = null;
		const seen = load({
			onCall: (opts) => {
				if (opts.method.endsWith('check_authorization_status')) opts.callback({ message });
			}
		});
		const frm = makeForm();
		frm.fields_dict = { ibanity_authorization_status: { $wrapper: { html: (h) => (html = h) } } };
		seen.handlers.update_ibanity_authorization_status(frm);
		return html;
	}

	test('a failed check shows the returned reason, escaped, not "Not Authorized"', () => {
		const html = statusHtml({ success: false, is_authorized: false, error: 'mTLS <b>key</b> unusable' });
		expect(html).toContain('mTLS &lt;b&gt;key&lt;/b&gt; unusable');
		expect(html).not.toContain('<b>key</b>');
		expect(html).not.toContain('Not Authorized');
	});

	test('control: a plain "not authorized" answer still invites authorization', () => {
		const html = statusHtml({ success: true, is_authorized: false });
		expect(html).toContain('Not Authorized');
		expect(html).toContain('Authorize with Ibanity');
	});

	test('control: an authorized answer still says Authorized', () => {
		expect(statusHtml({ success: true, is_authorized: true })).toContain('Authorized');
	});
});
