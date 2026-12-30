/* eslint-disable no-eval -- the shipped page scripts are plain browser JS inside templates; evaluating them is the only way to drive the real code. */
/**
 * @fileoverview Names and server text must be shown as text on three staff forms (Team, Chapter
 * Role, Event Contact Campaign) and two staff pages (dues coverage manager, Mollie member
 * reconciliation).
 *
 * The REAL shipped scripts are evaluated with only the framework edge stubbed and the shared text
 * helpers loaded as the site loads them. Every string a script hands to a dialog, an intro line,
 * a toast or a field label is parsed by jsdom, and the property asserted is on the parsed DOM: no
 * element came out of the value, and the text reads back exactly as it was typed.
 */

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = path.join(__dirname, '../..');
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');

const HELPERS_SRC = read('public/js/utils/operation-result-helpers.js');
const TEAM_SRC = read('verenigingen/doctype/team/team.js');
const CHAPTER_ROLE_SRC = read('verenigingen/doctype/chapter_role/chapter_role.js');
const CAMPAIGN_SRC = read('verenigingen/doctype/event_contact_campaign/event_contact_campaign.js');

const ESCAPE_MAP = {
	'&': '&amp;',
	'<': '&lt;',
	'>': '&gt;',
	'"': '&quot;',
	"'": '&#39;',
	'`': '&#x60;',
	'=': '&#x3D;'
};
const escape_html = (txt) => (txt == null ? '' : String(txt).replace(/[&<>"'`=]/g, (c) => ESCAPE_MAP[c] || c));
const translate = (s, args) => String(s).replace(/\{(\d+)\}/g, (m, i) => (args ? args[i] : m));

const MARKUP = '<b id="typed-markup">bold</b>';
const IMG = '<img id="typed-img" src=x onerror=alert(1)>';
const TYPED = "O'Brien & Sons Crèdit café";
// Typed literally by staff: it only looks like an entity and must stay as typed.
const LOOKS_ENCODED = 'R&amp;D';

function dom(html) {
	const wrap = document.createElement('div');
	wrap.innerHTML = html;
	return wrap;
}

function expectOnlyText(root) {
	expect(root.querySelectorAll('#typed-markup, #typed-img, img, b').length).toBe(0);
}

/** A desk-like context: records dialogs, messages and toasts; frappe.call is answered from `answers`. */
function desk(answers = {}) {
	const seen = { dialogs: [], msgprints: [], alerts: [], handlers: {} };
	const ctx = {
		console,
		window: {},
		__: translate,
		frappe: {
			utils: { escape_html },
			ui: {
				form: { on: (doctype, handlers) => (seen.handlers[doctype] = handlers) },
				Dialog: class {
					constructor(opts) {
						seen.dialogs.push(opts);
						this.show = () => {};
						this.hide = () => {};
						this.get_value = () => 1;
					}
				}
			},
			provide(namespace) {
				namespace.split('.').reduce((o, key) => (o[key] = o[key] || {}), ctx);
			},
			call(opts) {
				const key = Object.keys(answers).find((name) => opts.method.endsWith(name));
				if (answers[key] && answers[key].failed_request) {
					opts.error(answers[key].failed_request);
				} else {
					opts.callback({ message: answers[key] });
				}
			},
			confirm: (text, yes) => yes(),
			msgprint: (m) => seen.msgprints.push(m),
			show_alert: (m) => seen.alerts.push(m)
		}
	};
	vm.createContext(ctx);
	vm.runInContext(HELPERS_SRC, ctx);
	return { ctx, seen };
}

function roleProfileSummary(doc) {
	const { ctx } = desk();
	vm.runInContext(TEAM_SRC, ctx);
	vm.runInContext('globalThis.__render = generate_role_profile_summary_html', ctx);
	return dom(ctx.__render({ doc }));
}

const teamDoc = (over = {}) => ({
	default_role_profile: 'Default Profile',
	enable_role_specific_profiles: 1,
	role_specific_profiles: [{ team_role: 'Team Leader', role_profile: 'Leader Profile' }],
	...over
});

describe('Team form: role profile summary shows names as text', () => {
	test('markup in the default role profile is text, not elements', () => {
		const root = roleProfileSummary(teamDoc({ default_role_profile: MARKUP + IMG }));
		expectOnlyText(root);
		expect(root.querySelector('p.text-success').textContent.trim()).toBe(MARKUP + IMG);
	});

	test.each(['team_role', 'role_profile'])('markup in the %s of an assignment is text, not elements', (key) => {
		const row = { team_role: 'Team Leader', role_profile: 'Leader Profile', [key]: MARKUP + IMG };
		const root = roleProfileSummary(teamDoc({ role_specific_profiles: [row] }));
		expectOnlyText(root);
		expect(root.querySelector('li').textContent.trim()).toBe(`${row.team_role}: ${row.role_profile}`);
	});

	test('control: apostrophe, ampersand and Dutch characters read as typed, once-escaped', () => {
		const root = roleProfileSummary(
			teamDoc({
				default_role_profile: TYPED,
				role_specific_profiles: [{ team_role: TYPED, role_profile: LOOKS_ENCODED }]
			})
		);
		expect(root.querySelector('p.text-success').textContent.trim()).toBe(TYPED);
		expect(root.querySelector('li').textContent.trim()).toBe(`${TYPED}: ${LOOKS_ENCODED}`);
	});

	test('control: the page keeps its own structure', () => {
		const root = roleProfileSummary(teamDoc());
		expect(root.querySelectorAll('h5').length).toBe(2);
		expect(root.querySelectorAll('li i.fa-user').length).toBe(1);
	});
});

function applyRoleProfilesFailure(text) {
	const { ctx, seen } = desk({ bulk_assign_team_role_profiles: { failed_request: { message: text } } });
	vm.runInContext(TEAM_SRC, ctx);
	ctx.window.apply_role_profiles_to_team_members({ doc: { name: 'TEAM-1' } });
	return dom(seen.msgprints[0]);
}

describe('Team form: a failed role profile run shows the server text as text', () => {
	test('markup in the server text is text, not elements', () => {
		const root = applyRoleProfilesFailure(MARKUP + IMG);
		expectOnlyText(root);
		expect(root.textContent).toBe(`Error applying role profiles: ${MARKUP}${IMG}`);
	});

	test('control: apostrophe and ampersand read as sent, once-escaped', () => {
		expect(applyRoleProfilesFailure(TYPED).textContent).toBe(`Error applying role profiles: ${TYPED}`);
	});
});

function chaptersUsingRole(role_name, rows) {
	const { ctx, seen } = desk({ get_list: rows });
	vm.runInContext(CHAPTER_ROLE_SRC, ctx);
	const buttons = {};
	seen.handlers['Chapter Role'].refresh({
		doc: { name: role_name, role_name },
		page: { set_indicator() {} },
		set_intro() {},
		add_custom_button: (label, action) => (buttons[label] = action)
	});
	buttons['View Chapters Using This Role']();
	return { title: dom(seen.msgprints[0].title), table: dom(seen.msgprints[0].message) };
}

describe('Chapter Role form: the chapters dialog shows names as text', () => {
	const seat = (volunteer_name) => [{ name: 'Utrecht', volunteer: 'VOL-1', volunteer_name, is_active: 1 }];

	test('markup in the role name is text in the dialog title', () => {
		const { title } = chaptersUsingRole(MARKUP + IMG, seat('Plain Name'));
		expectOnlyText(title);
		expect(title.textContent).toBe(`Chapters Using Role: ${MARKUP}${IMG}`);
	});

	test('control: a role name with apostrophe, ampersand or entity-looking text reads as typed', () => {
		expect(chaptersUsingRole(TYPED, seat('x')).title.textContent).toBe(`Chapters Using Role: ${TYPED}`);
		expect(chaptersUsingRole(LOOKS_ENCODED, seat('x')).title.textContent).toBe(
			`Chapters Using Role: ${LOOKS_ENCODED}`
		);
	});

	test('markup in the seat holder name is text, and the link stays', () => {
		const { table } = chaptersUsingRole('Chair', seat(MARKUP + IMG));
		expectOnlyText(table);
		const link = table.querySelectorAll('td a')[1];
		expect(link.textContent).toBe(MARKUP + IMG);
		expect(link.getAttribute('href')).toBe('/app/volunteer/VOL-1');
	});

	test('control: a seat holder name reads as typed, also when stored entity-encoded', () => {
		expect(chaptersUsingRole('Chair', seat(TYPED)).table.querySelectorAll('td a')[1].textContent).toBe(TYPED);
		const stored = chaptersUsingRole('Chair', seat('O&#x27;Brien &amp; Sons'));
		expect(stored.table.querySelectorAll('td a')[1].textContent).toBe("O'Brien & Sons");
	});

	test('control: a seat holder without a name is listed by id', () => {
		expect(chaptersUsingRole('Chair', seat('')).table.querySelectorAll('td a')[1].textContent).toBe('VOL-1');
	});
});

function otherChairRoles(names) {
	const { ctx, seen } = desk({ get_list: names.map((role_name) => ({ name: role_name, role_name })) });
	vm.runInContext(CHAPTER_ROLE_SRC, ctx);
	vm.runInContext('globalThis.__check = check_for_duplicate_chair_roles', ctx);
	const intros = [];
	ctx.__check({ doc: { name: 'This Role' }, set_intro: (text) => intros.push(text) });
	return { intro: dom(intros[0]), dialog: dom(seen.msgprints[0].message) };
}

describe('Chapter Role form: other chair roles are listed as text', () => {
	test('markup in a role name is text in the intro line', () => {
		const { intro } = otherChairRoles([MARKUP, IMG]);
		expectOnlyText(intro);
		expect(intro.textContent).toContain(`${MARKUP}, ${IMG}.`);
	});

	test('markup in a role name is text in the warning, one role per line', () => {
		const { dialog } = otherChairRoles([MARKUP, IMG]);
		expectOnlyText(dialog);
		expect(dialog.textContent).toContain(`• ${MARKUP}• ${IMG}`);
		// two breaks before the list, one between the two roles, two after
		expect(dialog.querySelectorAll('br').length).toBe(5);
	});

	test('control: apostrophe, ampersand and entity-looking names read as typed, once-escaped', () => {
		const { intro, dialog } = otherChairRoles([TYPED, LOOKS_ENCODED]);
		expect(intro.textContent).toContain(`${TYPED}, ${LOOKS_ENCODED}.`);
		expect(dialog.textContent).toContain(`• ${TYPED}• ${LOOKS_ENCODED}`);
	});
});

function distribute(volunteers, distribution) {
	const { ctx, seen } = desk({
		get_available_volunteers: volunteers,
		distribute_members: { status: 'success', message: 'Distributed 3 members among 2 volunteers', distribution }
	});
	vm.runInContext(CAMPAIGN_SRC, ctx);
	seen.handlers['Event Contact Campaign'].distribute_members({ doc: { name: 'CAMP-1' }, reload_doc() {} });
	const dialog = seen.dialogs[0];
	dialog.primary_action();
	return { labels: dialog.fields.slice(1).map((f) => dom(f.label)), summary: seen.msgprints[0] };
}

describe('Event Contact Campaign form: volunteer names are shown as text', () => {
	const volunteers = (name) => [
		{ name: 'VOL-1', volunteer_name: name },
		{ name: 'VOL-2', volunteer_name: 'Plain Name' }
	];

	test('markup in a volunteer name is text in the distribution summary', () => {
		const text = `${MARKUP}${IMG}: 2, Plain Name: 1`;
		const root = dom(distribute(volunteers('x'), text).summary.message);
		expectOnlyText(root);
		expect(root.textContent).toBe(text);
	});

	test('markup in a volunteer name is text in the volunteer tick boxes', () => {
		const { labels } = distribute(volunteers(MARKUP + IMG), 'x: 1');
		labels.forEach(expectOnlyText);
		expect(labels.map((l) => l.textContent)).toEqual([MARKUP + IMG, 'Plain Name']);
	});

	test('control: apostrophe, ampersand and Dutch characters read as typed, once-escaped', () => {
		const { labels, summary } = distribute(volunteers(TYPED), `${TYPED}: 2, Plain Name: 1`);
		expect(dom(summary.message).textContent).toBe(`${TYPED}: 2, Plain Name: 1`);
		expect(labels[0].textContent).toBe(TYPED);
	});

	test('control: a name stored already entity-encoded reads as typed, not double-escaped', () => {
		const stored = 'O&#x27;Brien &amp; Sons';
		const { labels, summary } = distribute(volunteers(stored), `${stored}: 2`);
		expect(dom(summary.message).textContent).toBe("O'Brien & Sons: 2");
		expect(labels[0].textContent).toBe("O'Brien & Sons");
	});

	test('control: a volunteer without a name is listed by id, and no summary means no dialog', () => {
		const { labels, summary } = distribute([{ name: 'VOL-9', volunteer_name: '' }], '');
		expect(labels[0].textContent).toBe('VOL-9');
		expect(summary).toBeUndefined();
	});
});

// ---------------------------------------------------------------------------------------------
// Staff pages: the script lives in an inline <script> of the template and runs on the window.
// ---------------------------------------------------------------------------------------------

/** The inline <script> that contains `marker`, with Jinja expressions blanked. */
function pageScript(rel, marker) {
	const blocks = [...read(rel).matchAll(/<script\b[^>]*>([\s\S]*?)<\/script\b[^>]*>/gi)].map((m) => m[1]);
	const block = blocks.find((b) => b.includes(marker));
	if (!block) {
		throw new Error(`no inline <script> containing ${marker} in ${rel}`);
	}
	return block.replace(/\{\{[^}]*\}\}/g, "''");
}

const page = { calls: [], msgprints: [], alerts: [] };

beforeAll(() => {
	// Every id a page script asks for exists, as on the rendered page.
	document.getElementById = (id) => {
		let el = document.body.querySelector(`[id="${id}"]`);
		if (!el) {
			el = document.createElement('div');
			el.id = id;
			document.body.appendChild(el);
		}
		return el;
	};
	window.frappe = {
		utils: { escape_html },
		provide: (ns) => ns.split('.').reduce((o, k) => (o[k] = o[k] || {}), window),
		ready: () => {},
		call: (opts) => page.calls.push(opts),
		msgprint: (m) => page.msgprints.push(m),
		show_alert: (m) => page.alerts.push(m)
	};
	window.__ = translate;
	window.confirm = () => true;
	window.eval(HELPERS_SRC);
	// The page keeps its loaded rows and the selection in script-scoped variables: the appended line
	// lets a test put one selected member there, as loading and ticking a row does.
	window.eval(
		`${pageScript('www/dues-coverage-manager.html', 'function generateSelectedInvoices')}
		window.__selectOneMember = (row) => { coverageData = [row]; selectedMembers.clear(); selectedMembers.add(row.member); };`
	);
	window.eval(pageScript('www/mollie_member_reconciliation.html', 'function applyQuickFix'));
});

beforeEach(() => {
	page.calls.length = 0;
	page.msgprints.length = 0;
	page.alerts.length = 0;
});

describe('dues coverage manager: server text in its dialogs is text', () => {
	function generate() {
		window.__selectOneMember({ member: 'M-1', member_name: 'Plain Name', catchup_amount: 10, catchup_periods: [] });
		window.generateSelectedInvoices();
		return page.calls[0];
	}
	const lastDialog = () => dom(page.msgprints[page.msgprints.length - 1].message);

	const outcomes = {
		'a refusal': (text) => generate().callback({ message: { success: false, error: { message: text } } }),
		'a failed request': (text) => generate().error({ message: { success: false, error: { message: text } } }),
		'a success message': (text) => generate().callback({ message: { success: true, message: text, data: {} } }),
		'a success message in the data': (text) =>
			generate().callback({ message: { success: true, data: { message: text } } })
	};

	test.each(Object.keys(outcomes))('markup in %s is text, not elements', (name) => {
		outcomes[name](`No active dues schedule found for ${MARKUP}${IMG}`);
		expectOnlyText(lastDialog());
		expect(lastDialog().textContent).toBe(`No active dues schedule found for ${MARKUP}${IMG}`);
	});

	test.each(Object.keys(outcomes))('control: %s with apostrophe and ampersand reads as sent', (name) => {
		outcomes[name](`Not billed for ${TYPED}`);
		expect(lastDialog().textContent).toBe(`Not billed for ${TYPED}`);
	});

	test('control: without server text the fixed messages are shown', () => {
		generate().callback({ message: { success: true, data: {} } });
		expect(lastDialog().textContent).toBe('Invoices generated successfully');
		generate().callback({ message: { success: false } });
		expect(lastDialog().textContent).toBe('Failed to generate invoices');
	});

	test('markup in a failed load request is text, not elements', () => {
		window.loadCoverageData();
		page.calls[0].error({ message: MARKUP + IMG });
		expectOnlyText(lastDialog());
		expect(lastDialog().textContent).toBe(MARKUP + IMG);
	});

	test('control: a failed load request without text shows the fixed message', () => {
		window.loadCoverageData();
		page.calls[0].error({});
		expect(lastDialog().textContent).toBe('Failed to load coverage data');
	});
});

describe('Mollie member reconciliation: update toasts show names and server text as text', () => {
	const actions = {
		'quick fix': () => window.applyQuickFix('M-1', 'sub_1', 'active', ''),
		'set subscription': () => window.setMemberSubscription('M-1', 'sub_1')
	};
	const updated = (message) => ({
		message: { success: true, data: { message, updated_member: { member_id: 'M-1' } } }
	});
	const lastToast = () => dom(page.alerts[page.alerts.length - 1].message);

	test.each(Object.keys(actions))('%s: markup in the member name is text, not elements', (name) => {
		actions[name]();
		page.calls[0].callback(updated(`Updated subscription_status for ${MARKUP}${IMG}`));
		expectOnlyText(lastToast());
		expect(lastToast().textContent).toBe(`Updated subscription_status for ${MARKUP}${IMG}`);
	});

	test.each(Object.keys(actions))('%s: markup in a refusal is text, not elements', (name) => {
		actions[name]();
		page.calls[0].callback({ message: { success: false, error: { message: MARKUP + IMG } } });
		expectOnlyText(lastToast());
		expect(lastToast().textContent).toBe(`Update failed: ${MARKUP}${IMG}`);
	});

	test.each(Object.keys(actions))('control: %s shows a name with apostrophe and ampersand as typed', (name) => {
		actions[name]();
		page.calls[0].callback(updated(`Updated subscription_status for ${TYPED}`));
		expect(lastToast().textContent).toBe(`Updated subscription_status for ${TYPED}`);
		actions[name]();
		page.calls[1].callback({ message: { success: false, error: { message: TYPED } } });
		expect(lastToast().textContent).toBe(`Update failed: ${TYPED}`);
	});

	test.each(Object.keys(actions))(
		'control: %s shows a name stored already entity-encoded as typed, not double-escaped',
		(name) => {
			actions[name]();
			page.calls[0].callback(updated('Updated subscription_status for O&#x27;Brien &amp; Sons'));
			expect(lastToast().textContent).toBe("Updated subscription_status for O'Brien & Sons");
		}
	);
});
