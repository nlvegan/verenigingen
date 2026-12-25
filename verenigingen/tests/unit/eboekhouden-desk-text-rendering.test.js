/**
 * @fileoverview Text that comes back from the E-Boekhouden API (account names, import
 * messages, error text) must be shown as text, not as markup, on the E-Boekhouden Migration
 * form and the E-Boekhouden Settings form.
 *
 * The REAL shipped scripts are evaluated in a vm context with the framework edge stubbed.
 * Every place the scripts hand HTML to the desk (dialog HTML fields, msgprint, show_alert,
 * confirm) is recorded, the recorded HTML is parsed by jsdom and the property checked is
 * "no element came out of the text" and "the text reads back as it was typed".
 */

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const DOCTYPE_DIR = path.join(__dirname, '../../e_boekhouden/doctype');
const MIGRATION_SRC = fs.readFileSync(
	path.join(DOCTYPE_DIR, 'e_boekhouden_migration/e_boekhouden_migration.js'),
	'utf8'
);
const SETTINGS_SRC = fs.readFileSync(path.join(DOCTYPE_DIR, 'e_boekhouden_settings/e_boekhouden_settings.js'), 'utf8');

const ESCAPE_MAP = {
	'&': '&amp;',
	'<': '&lt;',
	'>': '&gt;',
	'"': '&quot;',
	"'": '&#39;',
	'`': '&#x60;',
	'=': '&#x3D;'
};
// verbatim behaviour of frappe.utils.escape_html
const escape_html = (txt) => (txt == null ? '' : String(txt).replace(/[&<>"'`=]/g, (c) => ESCAPE_MAP[c] || c));

const MARKUP = '<b id="typed-markup">bold</b>';
const IMG = '<img id="typed-img" src=x onerror=alert(1)>';
const TYPED = "O'Brien & Sons\nsecond line";
const DUTCH = 'Crèdit café – naïve € 5';

function jqueryStub() {
	const chain = () => {
		const el = {
			val: () => '2024-01-01',
			html() {
				return el;
			},
			text() {
				return el;
			},
			find() {
				return el;
			},
			each() {
				return el;
			},
			prop() {
				return el;
			},
			removeClass() {
				return el;
			},
			addClass() {
				return el;
			},
			on() {
				return el;
			},
			remove() {
				return el;
			}
		};
		return el;
	};
	return chain;
}

function context() {
	const out = [];
	const calls = [];
	let responder = () => ({});
	const $ = jqueryStub();
	const record = (v) => {
		out.push(typeof v === 'string' ? v : v && v.message != null ? String(v.message) : '');
	};
	const ctx = {
		console: { log() {}, error() {}, warn() {} },
		window: { location: {} },
		$,
		jQuery: $,
		setTimeout: (fn) => {
			fn();
			return 0;
		},
		clearInterval() {},
		setInterval: () => 0,
		__: (s, a) => (a ? s.replace(/\{(\d+)\}/g, (_, i) => a[i]) : s),
		getErrorMessage: (m, d) => d,
		cstr: (v) => (v == null ? '' : String(v)),
		verenigingen: { suppressPasswordAutofill() {} },
		frappe: {
			boot: {},
			session: {},
			realtime: { on() {}, off() {} },
			datetime: {
				str_to_user: (x) => x,
				get_today: () => '2024-06-01',
				add_days: () => '2024-03-01',
				now_datetime: () => ''
			},
			utils: { escape_html },
			ui: {
				form: { on() {} },
				Dialog: class {
					constructor(opts) {
						this.opts = opts;
						this.fields_dict = {};
						(opts.fields || []).forEach((f) => {
							if (f.options && typeof f.options === 'string' && f.fieldtype === 'HTML') {
								out.push(f.options);
							}
							this.fields_dict[f.fieldname] = {
								df: f,
								refresh() {},
								$wrapper: { html: (h) => out.push(h) }
							};
						});
						this.$wrapper = $();
						this.show = () => {};
						this.hide = () => {};
						this.get_value = () => '';
						this.set_value = () => {};
					}
				}
			},
			call(opts) {
				calls.push(opts);
				if (opts.callback) {
					opts.callback({ message: responder(opts) });
				}
			},
			db: { set_value() {} },
			confirm(message, ok) {
				record(message);
				if (ok) {
					ok();
				}
			},
			show_alert: (a) => record(a),
			msgprint: (m) => record(m),
			provide() {},
			require() {}
		}
	};
	ctx.window.location = {};
	vm.createContext(ctx);
	return {
		ctx,
		out,
		calls,
		respondWith(fn) {
			responder = typeof fn === 'function' ? fn : () => fn;
		}
	};
}

let activeOut = [];

function frmStub(extra = {}) {
	const buttons = {};
	const handlers = {};
	const frm = {
		dashboard: { clear_headline() {}, add_progress: (title, percent, message) => activeOut.push(message) },
		doc: { name: 'MIG-1', company: 'Co', migration_status: 'Completed' },
		selected_migration_type: 'preview',
		is_new: () => false,
		set_value() {},
		save: () => Promise.resolve(),
		reload_doc: () => Promise.resolve(),
		dirty() {},
		toggle_display() {},
		add_custom_button: (label, fn) => {
			buttons[label] = fn;
			return { addClass() {} };
		},
		...extra
	};
	return { frm, buttons, handlers };
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function dom(html) {
	const wrap = document.createElement('div');
	wrap.innerHTML = html;
	return wrap;
}

function load(src) {
	const h = context();
	activeOut = h.out;
	const forms = {};
	h.ctx.frappe.ui.form.on = (doctype, handlers) => {
		if (typeof handlers === 'object') {
			forms[doctype] = Object.assign(forms[doctype] || {}, handlers);
		}
	};
	vm.runInContext(src, h.ctx);
	h.forms = forms;
	h.fn = (name) => {
		vm.runInContext(`globalThis.__${name} = ${name}`, h.ctx);
		return h.ctx[`__${name}`];
	};
	return h;
}

const noMarkup = (root) => {
	expect(root.querySelectorAll('#typed-markup, #typed-img, img').length).toBe(0);
};

function shown(h) {
	return dom(h.out.join('\n<!-- -->\n'));
}

// ---------------------------------------------------------------- migration form

describe('E-Boekhouden Migration form shows API text as text', () => {
	const sites = [
		[
			'analysis dialog: mutation type, account type, insight, dates, counts',
			async (h, v) => {
				h.respondWith({
					success: true,
					date_range: { earliest_date: v, latest_date: v },
					total_estimate: v,
					total_mutations: v,
					mutation_types: { [v]: 3 },
					account_summary: { [v]: 2, actual_receivable_accounts: v },
					entity_summary: { unique_customers: v, unique_suppliers: v },
					insights: [v]
				});
				h.fn('analyze_eboekhouden_data')(frmStub().frm);
			}
		],
		[
			'analysis failure',
			async (h, v) => {
				h.respondWith({ success: false, error: v });
				h.fn('analyze_eboekhouden_data')(frmStub().frm);
			}
		],
		[
			'start migration failure',
			async (h, v) => {
				h.respondWith({ success: false, error: v });
				h.fn('handle_start_migration')(frmStub().frm);
				await flush();
			}
		],
		[
			'connection test success message',
			async (h, v) => {
				h.respondWith({ success: true, message: v });
				h.fn('test_api_connection')();
			}
		],
		[
			'connection test failure',
			async (h, v) => {
				h.respondWith({ success: false, error: v });
				h.fn('test_api_connection')();
			}
		],
		[
			'account type review table',
			async (h, v) => {
				h.respondWith({
					success: true,
					data: {
						issues: [{ account_name: v, current_type: v, suggested_type: v, reason: v }]
					}
				});
				h.fn('check_account_types')(frmStub().frm);
			}
		],
		[
			'cleanup failure and success alert',
			async (h, v) => {
				h.respondWith({ success: false, error: v });
				h.fn('perform_cleanup_action')(frmStub().frm, 0, 0);
				h.fn('perform_cleanup')(frmStub().frm, 0);
				h.respondWith({ success: true, message: v });
				h.fn('perform_cleanup_action')(frmStub().frm, 0, 0);
			}
		],
		[
			'chart of accounts import failure',
			async (h, v) => {
				h.respondWith({ success: false, error: v });
				h.fn('start_coa_import')(frmStub().frm);
			}
		],
		[
			'single account type update failure',
			async (h, v) => {
				h.respondWith({ success: false, error: v });
				h.fn('update_single_account_type')('ACC', 'Bank', 'Co', $stub());
			}
		],
		[
			'soap transaction import failure',
			async (h, v) => {
				h.respondWith({ success: false, error: v });
				h.fn('import_transactions_soap')(frmStub().frm, {});
				await flush();
			}
		],
		[
			'rest api status message',
			async (h, v) => {
				h.respondWith({ configured: true, working: false, message: v });
				h.fn('import_transactions_rest')(frmStub().frm, {}, 'recent');
			}
		],
		[
			'rest transaction import failure',
			async (h, v) => {
				h.respondWith((o) =>
					o.method.endsWith('check_rest_api_status')
						? { configured: true, working: true }
						: { success: false, error: v }
				);
				h.fn('import_transactions_rest')(frmStub().frm, {}, 'recent');
				await flush();
				await flush();
			}
		],
		[
			'rest transaction import save failure',
			async (h, v) => {
				h.respondWith({ configured: true, working: true });
				const { frm } = frmStub({ save: () => Promise.reject(new Error(v)) });
				h.fn('import_transactions_rest')(frm, {}, 'recent');
				await flush();
				await flush();
			}
		],
		[
			'account mapping dialog',
			async (h, v) => {
				h.fn('show_account_mapping_dialog')(frmStub().frm, [
					{ eb_account: v, erp_account: v, account_type: v }
				]);
			}
		],
		[
			'opening balance summary, details and errors',
			async (h, v) => {
				h.respondWith({
					success: true,
					result: { imported: v, debug_info: [v], errors: [v] }
				});
				h.fn('start_opening_balance_import')(frmStub().frm, {});
				await flush();
			}
		],
		[
			'opening balance failure',
			async (h, v) => {
				h.respondWith({ success: false, error: v });
				h.fn('start_opening_balance_import')(frmStub().frm, {});
				await flush();
			}
		],
		[
			'opening balance save failure',
			async (h, v) => {
				const { frm } = frmStub({ save: () => Promise.reject(new Error(v)) });
				h.fn('start_opening_balance_import')(frm, {});
				await flush();
			}
		],
		[
			'tools menu: connection test success and failure',
			async (h, v) => {
				const { frm, buttons } = frmStub();
				h.fn('add_tools_dropdown')(frm);
				h.respondWith({ success: true, message: v });
				buttons['Debug Connection']();
				h.respondWith({ success: false, error: v });
				buttons['Debug Connection']();
			}
		],
		[
			'tools menu: quality check failure',
			async (h, v) => {
				const { frm, buttons } = frmStub();
				h.fn('add_tools_dropdown')(frm);
				h.respondWith({ success: false, error: v });
				buttons['Check Data Quality']();
			}
		],
		[
			'post-migration tools: quality check failure',
			async (h, v) => {
				const { frm, buttons } = frmStub();
				h.fn('add_post_migration_tools')(frm);
				h.respondWith({ success: false, error: v });
				buttons['Check Data Quality']();
			}
		],
		[
			'progress message under the progress bar',
			async (h, v) => {
				const { frm } = frmStub();
				frm.doc.current_operation = v;
				h.fn('show_migration_progress')(frm);
			}
		],
		[
			'data quality report',
			async (h, v) => {
				h.fn('show_data_quality_report')(frmStub().frm, {
					timestamp: v,
					company: v,
					issues: [{ type: v, description: v, count: v, examples: [v] }],
					statistics: { [v]: v },
					recommendations: [v, { priority: v, action: v, description: v, impact: v }, { note: v }]
				});
			}
		]
	];

	function $stub() {
		return jqueryStub()();
	}

	test.each(sites)('%s: markup is text, not elements', async (name, drive) => {
		const h = load(MIGRATION_SRC);
		await drive(h, MARKUP + IMG);
		await flush();
		expect(h.out.length).toBeGreaterThan(0);
		const root = shown(h);
		noMarkupIn(root);
		expect(root.textContent).toContain(MARKUP);
	});

	test.each(sites)(
		'%s: control, ordinary text, Dutch characters, & and a line break read as typed',
		async (name, drive) => {
			const h = load(MIGRATION_SRC);
			await drive(h, TYPED + DUTCH);
			await flush();
			const root = shown(h);
			expect(root.textContent).toContain(TYPED + DUTCH);
			expect(root.textContent).not.toContain('&amp;');
			expect(root.textContent).not.toContain('&#39;');
		}
	);

	function noMarkupIn(root) {
		noMarkup(root);
	}
});

// ---------------------------------------------------------------- settings form

describe('E-Boekhouden Settings form shows API text as text', () => {
	function settingsDriver(run) {
		return async (h, v) => {
			const handlers = h.forms['E-Boekhouden Settings'];
			const { frm, buttons } = frmStub({
				doc: {
					api_token: 'token',
					default_company: 'Co',
					group_type_mappings: [{}],
					cost_center_mappings: [{}],
					balance_sheet_group_mappings: '1000 Debiteuren',
					pl_group_mappings: '8000 Omzet'
				},
				refresh_field() {},
				add_child: () => ({}),
				clear_table() {}
			});
			handlers.refresh(frm);
			await run({ h, v, frm, buttons, handlers });
			await flush();
		};
	}

	const failure = (label) => [
		`${label} failure`,
		settingsDriver(({ h, v, buttons }) => {
			h.respondWith({ success: false, error: v });
			buttons[label]();
		})
	];

	const sites = [
		failure('Preview Re-classification'),
		failure('Apply Re-classification'),
		failure('Preview Reorganization'),
		failure('Apply Reorganization'),
		failure('Preview Cost Center Creation'),
		failure('Create Cost Centers'),
		[
			'migration test result values',
			settingsDriver(({ v, frm }) => {
				frm.show_migration_test_results(
					{
						message: { success: true, result: v, total_records: v, imported_records: v, failed_records: v }
					},
					'Account'
				);
			})
		],
		[
			'migration test failure',
			settingsDriver(({ v, frm }) => {
				frm.show_migration_test_results({ message: { success: false, error: v } }, 'Account');
			})
		],
		[
			'rebuild account tree failure',
			settingsDriver(({ h, v, handlers, frm }) => {
				h.respondWith({ success: false, error: v });
				handlers.rebuild_account_tree_button(frm);
			})
		],
		[
			'group parse failure',
			settingsDriver(({ h, v, handlers, frm }) => {
				h.respondWith({ success: false, error: v });
				handlers.parse_groups_button(frm);
			})
		],
		[
			'group type parse failure',
			settingsDriver(({ h, v, handlers, frm }) => {
				h.respondWith({ success: false, error: v });
				frm.doc.group_type_mappings = [];
				handlers.parse_group_types_button(frm);
			})
		]
	];

	test.each(sites)('%s: markup is text, not elements', async (name, drive) => {
		const h = load(SETTINGS_SRC);
		await drive(h, MARKUP + IMG);
		expect(h.out.length).toBeGreaterThan(0);
		const root = shown(h);
		noMarkup(root);
		expect(root.textContent).toContain(MARKUP);
	});

	test.each(sites)(
		'%s: control, ordinary text, Dutch characters, & and a line break read as typed',
		async (name, drive) => {
			const h = load(SETTINGS_SRC);
			await drive(h, TYPED + DUTCH);
			const root = shown(h);
			expect(root.textContent).toContain(TYPED + DUTCH);
			expect(root.textContent).not.toContain('&amp;');
			expect(root.textContent).not.toContain('&#39;');
		}
	);
});
