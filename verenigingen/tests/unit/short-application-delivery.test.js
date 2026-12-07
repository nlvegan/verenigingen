/**
 * @fileoverview /word-lid must not submit a Regular application whose delivery questions are unanswered (#1968).
 * The selects start on a blank placeholder, so an applicant who never chose has no answer to post.
 */

global.frappe = { ready: jest.fn() };
global.__ = (s) => s;

require('../../public/js/short_application.js');

const { problems, refreshDeliveryOptions } = window.ShortApplication;

function render(magazine, starterGuide) {
	document.body.innerHTML = `
		<form id="f">
			<select name="magazine_delivery" class="delivery-select">
				<option value="">Choose</option><option value="Digitaal">Digital</option>
			</select>
			<select name="starter_guide_delivery" class="delivery-select">
				<option value="">Choose</option><option value="Geen">None</option>
			</select>
		</form>`;
	const form = document.getElementById('f');
	form.elements.magazine_delivery.value = magazine;
	form.elements.starter_guide_delivery.value = starterGuide;
	return form;
}

function data(form) {
	return {
		first_name: 'A',
		last_name: 'B',
		email: 'a@example.org',
		postal_code: '1234AB',
		house_number: '1',
		address_line1: 'Straat',
		city: 'Utrecht',
		frequency: 'Annual',
		amount: '10',
		consent: 1,
		join_reasons: [],
		magazine_delivery: form.elements.magazine_delivery.value,
		starter_guide_delivery: form.elements.starter_guide_delivery.value
	};
}

const PLAN = { id: 'p1', mode: 'Flexible', frequency: 'Annual', minimum: 0, postal_minimum: 0 };
const DELIVERY = 'Please choose how you want to receive the magazine and the starter guide.';

describe('short application delivery questions', () => {
	test('answered questions raise no problem', () => {
		const form = render('Digitaal', 'Geen');
		expect(problems({ form, isRegular: true, plan: PLAN }, data(form))).toEqual([]);
	});

	test.each([
		['', 'Geen'],
		['Digitaal', '']
	])('an unanswered question is a problem (magazine=%p, guide=%p)', (magazine, guide) => {
		const form = render(magazine, guide);
		expect(problems({ form, isRegular: true, plan: PLAN }, data(form))).toContain(DELIVERY);
	});

	test('a hidden question is not required', () => {
		const form = render('Digitaal', 'Geen');
		const posted = data(form);
		form.elements.starter_guide_delivery.remove();
		delete posted.starter_guide_delivery;
		expect(problems({ form, isRegular: true, plan: PLAN }, posted)).toEqual([]);
	});

	test('an address abroad leaves an unanswered question unanswered', () => {
		document.body.innerHTML = `
			<form id="f">
				<input name="country" value="Belgium">
				<select name="magazine_delivery" class="delivery-select">
					<option value="" selected>Choose</option>
					<option value="Digitaal">Digital</option><option value="Papier">Paper</option>
				</select>
				<select name="starter_guide_delivery" class="delivery-select">
					<option value="">Choose</option>
					<option value="Digitaal">Digital</option><option value="Papier" selected>Paper</option>
				</select>
			</form>`;
		const form = document.getElementById('f');
		// Abroad, paper is not available: a paper choice is undone back to unanswered, never swapped for
		// another option the applicant did not pick.
		refreshDeliveryOptions(form);
		expect(form.elements.magazine_delivery.value).toBe('');
		expect(form.elements.starter_guide_delivery.value).toBe('');
		expect(form.elements.starter_guide_delivery.selectedOptions[0].disabled).toBe(false); // control
	});

	test('a Dutch address leaves unanswered questions unanswered', () => {
		// refresh runs on load and on every change/input event, so it must never fill in a blank.
		const form = render('', '');
		const country = document.createElement('input');
		country.name = 'country';
		country.value = 'Netherlands';
		form.appendChild(country);
		refreshDeliveryOptions(form);
		expect(form.elements.magazine_delivery.value).toBe('');
		expect(form.elements.starter_guide_delivery.value).toBe('');
	});
	describe('paper delivery follows the home country the page was rendered with (#3438)', () => {
		function renderWithHome(home, country) {
			document.body.innerHTML = `
				<form id="f" data-home-country="${home}">
					<input name="country" value="${country}">
					<select name="magazine_delivery" class="delivery-select">
						<option value="">Choose</option>
						<option value="Digitaal">Digital</option><option value="Papier" selected>Paper</option>
					</select>
				</form>`;
			const form = document.getElementById('f');
			refreshDeliveryOptions(form);
			return form.elements.magazine_delivery;
		}

		test('a Belgian association keeps paper for a Belgian address and refuses it for a Dutch one', () => {
			expect(renderWithHome('Belgium', 'Belgium').value).toBe('Papier');
			const abroad = renderWithHome('Belgium', 'Netherlands');
			expect(abroad.value).toBe('');
			expect(abroad.querySelector('option[value="Papier"]').disabled).toBe(true);
		});

		test('Netherlands as home country behaves as before', () => {
			expect(renderWithHome('Netherlands', 'Netherlands').value).toBe('Papier');
			expect(renderWithHome('Netherlands', 'Belgium').value).toBe('');
		});

		test('with no home country configured paper is unavailable everywhere', () => {
			expect(renderWithHome('', 'Netherlands').value).toBe('');
			expect(renderWithHome('', 'Belgium').value).toBe('');
		});
	});
});
