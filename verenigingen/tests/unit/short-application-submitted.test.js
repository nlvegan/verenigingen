/**
 * @fileoverview After a successful /word-lid submit the whole door body (intro and form) gives way to a
 * "check your inbox" panel (#4251). The server answers alike whether or not the address belongs to a
 * member, so the panel may depend on `success` alone and never on the rest of the response.
 */

global.frappe = { ready: jest.fn(), call: jest.fn() };
global.__ = (s) => s;

require('../../public/js/short_application.js');

const init = frappe.ready.mock.calls[0][0];
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function renderDoor(email) {
	document.body.innerHTML = `
		<h1>Maandlidmaatschap</h1>
		<div id="wl-door-body">
			<div id="intro">Intro</div>
			<form id="short-application-form" data-shape="Housemate" data-plans="[]">
				<input name="first_name" value="A"><input name="last_name" value="B">
				<input name="postal_code" value="1234AB"><input name="house_number" value="1">
				<input name="address_line1" value="Straat"><input name="city" value="Utrecht">
				<input name="email" value="${email}">
				<input name="housemate_of_name" value="C"><input name="housemate_confirmed" type="checkbox" value="1" checked>
				<p id="wl-error"></p><button id="wl-submit" type="submit">Go</button>
			</form>
		</div>
		<section id="wl-submitted" style="display:none">
			<h2 id="wl-submitted-heading" tabindex="-1">Check</h2>
			<p id="wl-submitted-address-row" style="display:none"><strong id="wl-submitted-address"></strong></p>
		</section>`;
	init();
	return document.getElementById('short-application-form');
}

async function submitWith(body, email = 'jan@example.org') {
	frappe.call.mockImplementation((opts) => opts.always(body));
	const form = renderDoor(email);
	form.dispatchEvent(new Event('submit', { cancelable: true }));
	await flush();
	const shown = (id) => document.getElementById(id).style.display !== 'none';
	return {
		bodyShown: shown('wl-door-body'),
		panelShown: shown('wl-submitted'),
		addressRowShown: shown('wl-submitted-address-row'),
		address: document.getElementById('wl-submitted-address').textContent,
		error: document.getElementById('wl-error').textContent,
		focused: document.activeElement.id
	};
}

describe('short application submitted panel', () => {
	beforeEach(() => {
		window.scrollTo = jest.fn();
	});

	test('a success hides intro and form, shows the panel with the typed address, focuses its heading', async () => {
		const out = await submitWith({ message: { success: true, message: 'Check your email' } });
		expect(out.bodyShown).toBe(false);
		expect(out.panelShown).toBe(true);
		expect(out.addressRowShown).toBe(true);
		expect(out.address).toBe('jan@example.org');
		expect(out.focused).toBe('wl-submitted-heading');
		expect(window.scrollTo).toHaveBeenCalledWith(0, 0);
	});

	test('the same panel whatever else the response says', async () => {
		const a = await submitWith({ message: { success: true, message: 'Check your email' } });
		const b = await submitWith({ message: { success: true, message: 'Something else', extra: 1 } });
		const c = await submitWith({ message: { success: true, message: '' } }); // the panel never reads the text
		expect(b).toEqual(a);
		expect(c).toEqual(a);
	});

	test('the typed address is text, never markup', async () => {
		const out = await submitWith({ message: { success: true, message: 'x' } }, '<img src=x onerror=1>@e.org');
		expect(out.address).toBe('<img src=x onerror=1>@e.org');
		expect(document.querySelector('#wl-submitted img')).toBeNull();
	});

	test('a failure leaves the form in place and the panel hidden', async () => {
		const out = await submitWith({ message: { success: false, message: 'Ongeldig' } });
		expect(out.bodyShown).toBe(true);
		expect(out.panelShown).toBe(false);
		expect(out.error).toBe('Ongeldig');
	});
});
