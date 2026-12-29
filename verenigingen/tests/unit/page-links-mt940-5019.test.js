/* eslint-env jest */
/* eslint-disable no-new-func -- the script of the block is text in a fixture; evaluating it drives the real code. */
/**
 * @fileoverview The block "Page Links" shows the link to /mt940_import to who may import (#5019).
 * The real html and script run as frappe.create_shadow_element runs them: with the shadow root as root_element.
 */
const blocks = require('../../fixtures/custom_html_block.json');

const block = blocks.find(({ name }) => name === 'Page Links');

function linksFor(canSubmit) {
	const host = document.createElement('div');
	const root = host.attachShadow({ mode: 'open' });
	root.innerHTML = block.html;
	const frappe = { model: { can_submit: (doctype) => canSubmit.includes(doctype) } };
	new Function('root_element', 'frappe', block.script || '')(root, frappe);
	return [...root.querySelectorAll('li a')].map((link) => link.getAttribute('href'));
}

describe('the link to /mt940_import in "Page Links" (#5019)', () => {
	test('is there for who may submit an "MT940 Import"', () => {
		expect(linksFor(['MT940 Import'])).toContain('/mt940_import');
	});

	test('is not there for others, who keep every other link', () => {
		const all = linksFor(['MT940 Import']);
		expect(all.length).toBeGreaterThan(10);
		expect(linksFor(['Sales Invoice'])).toEqual(all.filter((href) => href !== '/mt940_import'));
	});
});
