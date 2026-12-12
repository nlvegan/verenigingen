/**
 * @fileoverview Every frappe.ready handler a www page registers must actually run (#4225).
 *
 * On website pages `frappe.ready` only queues a function (frappe/templates/base.html) and
 * `frappe.trigger_ready` walks that queue ONCE, on DOM ready (frappe/website/js/website.js).
 * `frappe.require` loads a file through an async <script> tag (frappe/public/js/frappe/assets.js),
 * so a file required from inside a ready handler runs after the walk: any `frappe.ready(init)` in
 * it is queued and never called. On /word-lid that left the amount choices empty and the submit
 * handler unbound.
 *
 * This loads each page's real `{% block script %}` and the real scripts it names into a document
 * that reproduces those three Frappe behaviours, then counts handlers queued against handlers run.
 */
const fs = require('fs');
const path = require('path');
const { JSDOM } = require('jsdom');

const APP = path.resolve(__dirname, '../..');
const PUBLIC = path.join(APP, 'public');

function scriptBlock(template) {
	const html = fs.readFileSync(path.join(APP, template), 'utf8');
	const match = html.match(/{%\s*block script\s*%}([\s\S]*?){%\s*endblock\s*%}/);
	if (!match) {
		throw new Error(`${template} has no script block`);
	}
	// Jinja control lines only gate the block on the page having a door; render it as if it does.
	return match[1].replace(/{%[\s\S]*?%}/g, '');
}

function assetSource(url) {
	const relative = url.replace(/^\/assets\/verenigingen\//, '');
	return fs.readFileSync(path.join(PUBLIC, relative), 'utf8');
}

// Plain <script src> tags run in document order, as the browser parses them.
function inlineScriptTags(block) {
	return block.replace(
		/<script src="(\/assets\/verenigingen\/[^"]+)"><\/script>/g,
		(_, url) => `<script>${assetSource(url).replace(/<\/script/g, '<\\/script')}</script>`
	);
}

const FRAPPE_BOOT = `<script>
	window.frappe = { queued: 0, ran: 0 };
	frappe.ready_events = [];
	frappe.ready = function (fn) {
		frappe.queued += 1;
		frappe.ready_events.push(function () { frappe.ran += 1; fn(); });
	};
	frappe.trigger_ready = function () {
		frappe.ready_events.forEach(function (fn) { fn(); });
	};
	frappe.require = function (items, callback) {
		setTimeout(function () {
			items.forEach(function (url) { window.__loadAsset(url); });
			callback && callback();
		}, 0);
	};
	frappe.call = function () {};
	window.__ = function (s) { return s; };
	document.addEventListener('DOMContentLoaded', function () { frappe.trigger_ready(); });
</script>`;

function loadPage(template) {
	const html = `<!DOCTYPE html><html><head>${FRAPPE_BOOT}</head><body>${inlineScriptTags(
		scriptBlock(template)
	)}</body></html>`;
	const dom = new JSDOM(html, {
		runScripts: 'dangerously',
		beforeParse(window) {
			window.__loadAsset = (url) => window.eval(assetSource(url));
		}
	});
	return new Promise((resolve) => {
		dom.window.document.addEventListener('DOMContentLoaded', () => setTimeout(() => resolve(dom.window), 20));
	});
}

describe('www pages run every frappe.ready handler they queue (#4225)', () => {
	test.each(['www/word-lid.html', 'www/word-lid-bevestig.html', 'www/volunteer-bevestig.html'])(
		'%s',
		async (template) => {
			const window = await loadPage(template);
			expect(window.frappe.queued).toBeGreaterThan(0);
			expect(window.frappe.ran).toBe(window.frappe.queued);
		}
	);
});
