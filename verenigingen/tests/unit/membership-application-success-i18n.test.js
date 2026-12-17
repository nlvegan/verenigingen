/**
 * @fileoverview The /membership_application post-submit panel must go through __() (#4252),
 * so a Dutch applicant sees Dutch. Same wording as the /word-lid panel (#4251).
 *
 * `__` is stubbed with a marker that only a translated string can carry: a literal that
 * bypasses __() renders without it.
 */

global.__ = (s) => `NL:${s}`;
// The shared jQuery mock is inert; this one writes .html() into the real jsdom node.
global.$ = (selector) => ({
	html: (markup) => {
		document.querySelector(selector).innerHTML = markup;
	}
});

const fs = require('fs');
const path = require('path');

require('../../public/js/membership_application.js');

const { showSuccessMessage } = window.MembershipApplication.prototype;

describe('showSuccessMessage', () => {
	beforeEach(() => {
		document.body.innerHTML = '<div id="membership-application-form">the form</div>';
		window.scrollTo = jest.fn();
	});

	it('renders the heading and the confirm line through __()', () => {
		showSuccessMessage.call({}, { success: true });

		const panel = document.getElementById('membership-application-form');
		expect(panel.querySelector('h2').textContent).toBe('NL:Check your email');
		expect(panel.querySelector('p.lead').textContent).toBe('NL:Check your email to confirm your application.');
		expect(panel.textContent).not.toContain('the form');
	});
});

describe('nl.csv', () => {
	const csv = fs.readFileSync(path.join(__dirname, '../../translations/nl.csv'), 'utf8');

	it.each([
		['Check your email', 'Controleer je inbox'],
		['Check your email to confirm your application.', 'Controleer je inbox om je aanmelding te bevestigen.']
	])('translates %s', (source, dutch) => {
		expect(csv.split('\n')).toContain(`${source},${dutch},`);
	});
});
