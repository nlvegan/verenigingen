/**
 * @fileoverview "Save All Mappings" on the e-Boekhouden item-mapping page must report what the
 * server answered per row and keep the failed rows pending (#4660).
 *
 * The shipped inline script runs against the shipped markup in jsdom. `respond` follows the
 * WEBSITE frappe.call (frappe/website/js/website.js), not the desk one: the server messages are
 * shown, then `always(body)` runs, and only then `callback` (HTTP 200) or `error` (417 only). So a
 * flag set in `callback` is not there yet in `always`, and a 403, a 5xx or a lost connection
 * reaches `always` alone.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const APP = path.join(__dirname, '../..');
const PAGE = fs.readFileSync(path.join(APP, 'templates/pages/eboekhouden_item_mapping.html'), 'utf8');
const HELPERS = fs.readFileSync(path.join(APP, 'public/js/utils/operation-result-helpers.js'), 'utf8');
const TOOL = 'verenigingen.e_boekhouden.api.eboekhouden_item_mapping_tool';

const created = (code) => ({ status: 200, body: { message: { success: true, mapping: `MAP-${code}` } } });
const declined = (error) => ({ status: 200, body: { message: { success: false, error } } });
const thrown = (text, status = 417) => ({
	status,
	body: {
		exc_type: 'ValidationError',
		exception: `frappe.exceptions.ValidationError: ${text}`,
		_server_messages: JSON.stringify([JSON.stringify({ message: text })])
	}
});
const forbidden = () => ({ status: 403, body: { exc_type: 'PermissionError', _error_message: 'No access here' } });
const deadlock = () => ({
	status: 508,
	body: { exc_type: 'QueryDeadlockError', exception: 'x.QueryDeadlockError: busy' }
});
const malformed = () => ({ status: 502, body: {} });
const connectionLost = () => ({ status: 0, body: { readyState: 0, status: 0, statusText: 'error' } });

/** The part of jQuery this page uses, on real jsdom nodes. */
function jqueryOnDom() {
	const data = new WeakMap();
	const toNodes = (x) => {
		if (x instanceof Wrapped) return x.nodes;
		if (typeof x !== 'string') return [x];
		if (!x.trim().startsWith('<')) return [...document.querySelectorAll(x)];
		const template = document.createElement('template');
		template.innerHTML = x.trim();
		return [...template.content.children];
	};
	class Wrapped {
		constructor(nodes) {
			this.nodes = nodes;
		}

		each(fn) {
			this.nodes.forEach(fn);
			return this;
		}

		on(type, fn) {
			return this.each((n) => n.addEventListener(type, fn));
		}

		trigger(type) {
			return this.each((n) => n.dispatchEvent(new window.Event(type)));
		}

		click(fn) {
			return fn ? this.on('click', fn) : this.each((n) => n.click());
		}

		append(x) {
			return this.each((n) => n.append(...toNodes(x)));
		}

		empty() {
			return this.each((n) => n.replaceChildren());
		}

		html(x) {
			return this.empty().append(typeof x === 'string' && !x.trim().startsWith('<') ? `<span>${x}</span>` : x);
		}

		find(selector) {
			return new Wrapped(this.nodes.flatMap((n) => [...n.querySelectorAll(selector)]));
		}

		val(value) {
			return value === undefined ? this.nodes[0]?.value : this.each((n) => (n.value = value));
		}

		data(_key, value) {
			return this.each((n) => data.set(n, value));
		}

		prop(key, value) {
			return this.each((n) => (n[key] = value));
		}

		css(key, value) {
			return this.each((n) => (n.style[key] = value));
		}

		show() {
			return this.css('display', '');
		}

		hide() {
			return this.css('display', 'none');
		}

		addClass(name) {
			return this.each((n) => n.classList.add(name));
		}

		removeClass(name) {
			return this.each((n) => n.classList.remove(name));
		}
	}
	return (x) => new Wrapped(toNodes(x));
}

/** Open the page with accounts 8000, 8001, ... and pick ITEM-A for each of them. */
function openItemMappingPage(codes) {
	const script = PAGE.match(/<script>([\s\S]*?)<\/script\s*>/i)[1];
	document.body.innerHTML = PAGE.match(/<div class="container">[\s\S]*?(?=<style>)/)[0];

	const screen = { alerts: [], messages: [] };
	const server = { mapped: new Set(), reloadFails: false };
	const creates = [];
	const respond = (opts, { status, body }) => {
		if (body._server_messages) screen.messages.push({ message: 'server message' });
		opts.always?.(body);
		if (status === 200) opts.callback?.(body);
		if (status === 417) opts.error?.(body);
	};
	const frappe = {
		provide: () => {},
		ready: (fn) => fn(),
		show_alert: (m) => screen.alerts.push(m),
		msgprint: (m) => screen.messages.push(typeof m === 'string' ? { message: m } : m),
		call: (opts) => {
			if (opts.method === `${TOOL}.create_mapping`) {
				creates.push(opts);
			} else if (opts.method === `${TOOL}.get_unmapped_accounts` && server.reloadFails) {
				respond(opts, malformed());
			} else if (opts.method === `${TOOL}.get_unmapped_accounts`) {
				const accounts = codes
					.filter((code) => !server.mapped.has(code))
					.map((code) => ({ account_code: code, account_name: `Account ${code}`, root_type: 'Income' }));
				respond(opts, { status: 200, body: { message: { success: true, accounts } } });
			} else {
				respond(opts, { status: 200, body: { message: [] } });
			}
		}
	};
	const ctx = vm.createContext({
		frappe,
		verenigingen: { utils: {} },
		__: (text) => text,
		$: jqueryOnDom(),
		DOMParser: window.DOMParser
	});
	ctx.window = ctx;
	vm.runInContext(HELPERS, ctx);
	vm.runInContext(
		script
			.replace(/\{\{ default_company[^}]*\}\}/, '"Test Co"')
			.replace(/\{\{ items[^}]*\}\}/, '[{"name":"ITEM-A"},{"name":"ITEM-B"}]'),
		ctx
	);

	const byId = (id) => document.getElementById(id);
	const choose = (code, selector, value) => {
		const row = [...document.querySelectorAll('.mapping-row')].find((r) => r.cells[0].textContent === code);
		row.querySelector(selector).value = value;
		row.querySelector(selector).dispatchEvent(new window.Event('change'));
	};
	byId('load-unmapped').click();
	codes.forEach((code) => choose(code, '.item-select', 'ITEM-A'));

	return {
		screen,
		server,
		creates,
		choose,
		save: () => byId('save-all').click(),
		/** Answer the i-th create_mapping call; the server only stores a mapping it confirmed. */
		answer(i, response) {
			if (response.body.message?.success) server.mapped.add(creates[i].args.account_code);
			respond(creates[i], response);
		},
		rows: () =>
			[...document.querySelectorAll('.mapping-row')].map((r) => [
				r.cells[0].textContent,
				r.querySelector('.item-select').value,
				r.querySelector('.type-select').value,
				r.classList.contains('pending')
			]),
		visible: (id) => byId(id).style.display !== 'none',
		barWidth: () => byId('progress-bar').style.width,
		greens: () => screen.alerts.filter((a) => a.indicator === 'green').map((a) => a.message),
		summaries: () => screen.messages.filter((m) => /done,/.test(m.message)).map((m) => m.message)
	};
}

function saveAll(responses) {
	const page = openItemMappingPage(responses.map((_r, i) => `${8000 + i}`));
	page.save();
	expect(page.creates).toHaveLength(responses.length);
	responses.forEach((response, i) => page.answer(i, response));
	return page;
}

describe('Save All on the e-Boekhouden item-mapping page (#4660)', () => {
	test('all rows created: green alert, nothing pending, no dialog', () => {
		const page = saveAll([created(1), created(2)]);

		expect(page.greens()).toEqual(['All mappings created successfully!']);
		expect(page.screen.messages).toEqual([]);
		expect(page.barWidth()).toBe('100%');
		expect(page.visible('save-all')).toBe(false);
		expect(page.visible('progress-section')).toBe(false);
		expect(page.rows()).toEqual([]);
	});

	test.each([
		['a {success: false} answer', declined('Item ITEM-A does not exist'), 'Item ITEM-A does not exist'],
		['a thrown error', thrown('Rate limit reached'), 'Rate limit reached'],
		['a permission error', forbidden(), 'No access here'],
		['a deadlock', deadlock(), 'busy'],
		['an unreadable answer', malformed(), 'No confirmation received'],
		['a lost connection', connectionLost(), 'No confirmation received'],
		['a 200 without a result', { status: 200, body: {} }, 'No confirmation received']
	])('one of three ends in %s: it is named and stays pending', (_label, response, reason) => {
		const page = saveAll([created(0), response, created(2)]);

		expect(page.greens()).toEqual([]);
		expect(page.summaries()).toEqual([`2 done, 1 failed<br><br>8001: ${reason}`]);
		expect(page.barWidth()).toBe('100%');
		expect(page.visible('progress-section')).toBe(false);
		expect(page.visible('save-all')).toBe(true);
		expect(page.rows()).toEqual([['8001', 'ITEM-A', 'Sales', true]]);
	});

	test('a retry sends only the failed row, with the choices made for it', () => {
		const page = openItemMappingPage(['8000', '8001']);
		page.choose('8001', '.item-select', 'ITEM-B');
		page.choose('8001', '.type-select', 'Both');
		page.save();
		page.answer(1, declined('no'));
		page.answer(0, created(0));
		page.save();

		expect(page.creates).toHaveLength(3);
		expect(page.creates[2].args).toMatchObject({
			account_code: '8001',
			item_code: 'ITEM-B',
			transaction_type: 'Both'
		});
		expect(page.barWidth()).toBe('0%');
		page.answer(2, created(1));
		expect(page.greens()).toEqual(['All mappings created successfully!']);
	});

	test('a row the server stored without confirming is no longer pending', () => {
		const page = openItemMappingPage(['8000', '8001']);
		page.save();
		page.server.mapped.add('8000');
		page.answer(0, connectionLost());
		page.answer(1, declined('no'));
		page.save();

		expect(page.creates.slice(2).map((c) => c.args.account_code)).toEqual(['8001']);
	});

	test('a stored row is not sent again when the reload fails', () => {
		const page = openItemMappingPage(['8000', '8001']);
		page.server.reloadFails = true;
		page.save();
		page.answer(0, created(0));
		page.answer(1, declined('no'));
		page.save();

		expect(page.creates.slice(2).map((c) => c.args.account_code)).toEqual(['8001']);
	});

	test.each([
		['works', false],
		['fails', true]
	])('a choice made during a successful save stays pending when the reload %s', (_label, reloadFails) => {
		const page = openItemMappingPage(['8000', '8001', '8002']);
		page.choose('8002', '.item-select', '');
		page.server.reloadFails = reloadFails;
		page.save();
		expect(page.creates).toHaveLength(2);
		page.choose('8002', '.item-select', 'ITEM-B');
		page.answer(0, created(0));
		page.answer(1, created(1));

		expect(page.greens()).toEqual(['All mappings created successfully!']);
		expect(page.visible('save-all')).toBe(true);
		page.save();
		expect(page.creates.slice(2).map((c) => [c.args.account_code, c.args.item_code])).toEqual([['8002', 'ITEM-B']]);
	});

	test('a second click while saving does not send the rows again', () => {
		const page = openItemMappingPage(['8000']);
		page.save();
		page.save();
		expect(page.creates).toHaveLength(1);

		page.answer(0, declined('no'));
		page.save();
		expect(page.creates).toHaveLength(2);
	});

	test('the account code and the server text are escaped', () => {
		const page = openItemMappingPage(['80&00']);
		page.save();
		page.answer(0, declined('<img src=x onerror=alert(1)>'));

		expect(page.summaries()).toEqual(['0 done, 1 failed<br><br>80&amp;00: &lt;img src=x onerror=alert(1)&gt;']);
	});
});
