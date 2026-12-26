/**
 * @fileoverview #4961: the amount an applicant types on /apply_for_membership is the amount that is shown
 * and sent. An own amount was read before anything was typed, so it was sent as 0 and the member was billed
 * the standard amount; an amount calculated from the income stayed behind when another plan was chosen.
 *
 * Runs the page's own markup and inline script with the real membership_application.js. Only the server call
 * (frappe.call) and the Jinja expressions are replaced.
 */

const fs = require('fs');
const path = require('path');

global.frappe = global.frappe || {};
global.frappe.provide = global.frappe.provide || (() => {});
require('../../public/js/membership_application.js');
global.ContributionCalculator = require('../../public/js/contribution_calculator.js');

const read = (file) => fs.readFileSync(path.join(__dirname, '../../templates', file), 'utf8');
const plain = (source) =>
	source
		.replace(/\{\{\s*_\(\s*"((?:[^"\\]|\\.)*)"\s*\)\s*\}\}/g, '$1')
		.replace(/\{\{[^}]*tojson[^}]*\}\}/g, '{}')
		.replace(/\{\{[^}]*\}\}/g, '1')
		.replace(/\{%[^%]*%\}/g, '');

const PAGE = read('pages/apply_for_membership.html');
const between = (text, start, end) => text.slice(text.indexOf(start), text.indexOf(end, text.indexOf(start)));
const STEP = plain(between(PAGE, '<div id="payment-plan-phase"', '{% if enable_volunteer_signup %}'));
const TYPE_ERROR = plain(PAGE.match(/<div [^>]*id="membership_type_error".*<\/div>/)[0]);
const CALCULATOR = plain(read('includes/contribution_calculator.html'));
const SCRIPT = plain(
	between(PAGE, '// Two-phase membership selection functionality', '// Skills section functionality')
);

const flexible = (name, rate, lowest) => ({
	name,
	schedule_name: name,
	amount: rate,
	billing_frequency: 'Annual',
	currency: 'EUR',
	contribution_settings: {
		mode: 'Flexible',
		lowest_amount: lowest,
		allow_custom: true,
		default_multiplier: 1,
		suggestions: [1, 2].map((multiplier) => ({ multiplier, amount: rate * multiplier }))
	}
});
const FLEX = flexible('Flex plan', 20, 10);
const FREE = flexible('Free plan', 0, 0);
const FIXED = {
	...FLEX,
	name: 'Fixed plan',
	amount: 25,
	contribution_settings: { mode: 'Fixed', lowest_amount: 12.5 }
};
const INCOME = {
	...FLEX,
	name: 'Income plan',
	contribution_settings: { mode: 'Income-Based', lowest_amount: 10, calculation_type: 'Percentage', percentage: 0.5 }
};
const MONTHLY = { ...INCOME, name: 'Monthly plan', billing_frequency: 'Monthly' };
const weekly = (name, billing_frequency) => ({ ...INCOME, name, billing_frequency });
const CHEAP = { ...FIXED, name: 'Cheap plan', amount: 5, contribution_settings: { mode: 'Fixed', lowest_amount: 10 } };
const PLANS = {
	Week: [weekly('Weekly plan', 'Weekly')],
	WeekFlex: [{ ...FLEX, billing_frequency: 'Weekly' }],
	Periods: [INCOME, weekly('Weekly plan', 'Weekly'), weekly('Two months', 'Custom'), MONTHLY, FIXED],
	Cheap: [CHEAP],
	Month: [MONTHLY],
	One: [FLEX],
	Several: [FLEX, INCOME, FIXED],
	Free: [FREE]
};

const $id = (id) => document.getElementById(id);
const fire = (element, name) => element.dispatchEvent(new Event(name, { bubbles: true }));
let app;
let answers;

function pick(selector) {
	const radio = document.querySelector(selector);
	radio.checked = true;
	fire(radio, 'change');
}
const chooseType = (type) => pick(`input[name="membership_type_selection"][value="${type}"]`);
function choosePlan(name) {
	pick(`input[name="schedule_selection"][value="${name}"]`);
	jest.runAllTimers();
}
const chooseOwn = () => pick('input[name="payment_plan_selection"][data-custom="true"]');
function typeInto(id, text) {
	$id(id).value = text;
	fire($id(id), 'input');
}
function calculate(income) {
	typeInto('calc-monthly-income', income);
}
function sent() {
	const { selected_membership_type, selected_dues_schedule, custom_contribution_fee, uses_custom_amount } =
		app.getAdditionalFormData();
	return [selected_membership_type, selected_dues_schedule, custom_contribution_fee, uses_custom_amount];
}
/** The message that stops the applicant at this step, null when they can go on. */
function stoppedBy() {
	const goesOn = app.validateStepBasic(3);
	const shown = ['membership_type_error', 'payment_plan_error', 'amount_error']
		.map($id)
		.filter((box) => !box.classList.contains('hidden'));
	expect(shown).toHaveLength(goesOn ? 0 : 1);
	if (!goesOn) {
		expect(shown[0].closest('[style*="display: none"]')).toBeNull(); // the applicant can see it
		expect(shown[0].getAttribute('role')).toBe('alert');
	}
	return goesOn ? null : shown[0].textContent.replace(/\s+/g, ' ');
}

function openPage() {
	document.body.innerHTML = `
		${Object.keys(PLANS)
			.map(
				(name) =>
					`<label class="membership-type-option"><input type="radio" name="membership_type_selection" value="${name}"></label>`
			)
			.join('')}
		${TYPE_ERROR}${STEP}${CALCULATOR}`;
	jest.spyOn(window.MembershipApplication.prototype, 'init').mockImplementation(() => {}); // loads the page's lists
	app = new window.MembershipApplication({ enableVolunteerStep: true });
	window.membershipApp = app;
	window.calculatedContributionAmount = 0;
	// eslint-disable-next-line no-new-func -- the page's inline script, run as the browser does
	new Function(`${SCRIPT}\nwindow.applyCalculatedAmount = applyCalculatedAmount; initializeMembershipSelection();`)();
}

beforeEach(() => {
	jest.useFakeTimers();
	answers = [];
	global.frappe.call = ({ args, callback }) => {
		const answer = () => callback({ message: { success: true, schedules: PLANS[args.membership_type_name] } });
		return answers.held ? answers.push(answer) : answer();
	};
	openPage();
});
afterEach(() => jest.useRealTimers());

describe('what is typed is what is sent', () => {
	test('an own amount, also when it is typed again later', () => {
		chooseType('One');
		chooseOwn();
		typeInto('custom_contribution_fee', '15');
		expect(sent()).toEqual(['One', 'Flex plan', 15, true]);
		expect(stoppedBy()).toBeNull();

		typeInto('custom_contribution_fee', '17.50');
		expect(sent()).toEqual(['One', 'Flex plan', 17.5, true]);
	});

	test('the summary shows the amount that is sent', () => {
		const shown = {};
		const jquery = global.$;
		// Mock justified: the setup's $ is a stub without a DOM; this records what the page writes.
		global.$ = (selector) => ({
			val: () => '',
			is: () => false,
			text: (value) => (shown[selector] = value),
			hide() {},
			show() {}
		});
		app.getAllFormData = () => ({});
		try {
			chooseType('One');
			chooseOwn();
			app.updateConfirmationDisplay();
			expect(shown['#confirm-membership-fee']).toBe('Not set');
			typeInto('custom_contribution_fee', '15');
			app.updateConfirmationDisplay();
			expect(shown['#confirm-membership-fee']).toBe('€15.00');
			chooseType('Free');
			app.updateConfirmationDisplay();
			expect(shown['#confirm-membership-fee']).toBe('€0.00');
		} finally {
			global.$ = jquery;
		}
	});

	test('an amount is kept in whole cents', () => {
		chooseType('One');
		chooseOwn();
		typeInto('custom_contribution_fee', '15.456');
		expect(sent()[2]).toBe(15.46);
	});

	test('a suggested amount, a higher one and a fixed amount', () => {
		chooseType('One');
		expect(sent()).toEqual(['One', 'Flex plan', 20, false]);
		pick('input[data-multiplier="2"]');
		expect(sent()).toEqual(['One', 'Flex plan', 40, false]);
		chooseType('Several');
		choosePlan('Fixed plan');
		expect(sent()).toEqual(['Several', 'Fixed plan', 25, false]);
		expect(stoppedBy()).toBeNull();
	});

	test('the amount calculated from the income, after the button', () => {
		chooseType('Several');
		choosePlan('Income plan');
		calculate('3000');
		expect(sent()[2]).toBe(0);
		window.applyCalculatedAmount();
		expect(sent()).toEqual(['Several', 'Income plan', 180, true]);
		expect(stoppedBy()).toBeNull();
	});
});

test.each([
	['Month', 'Monthly plan', 'monthly', 15],
	['Several', 'Income plan', 'annually', 180]
])('the income is calculated for the period of the plan: %s', (membershipType, plan, period, amount) => {
	chooseType(membershipType);
	jest.runAllTimers();
	if (membershipType === 'Several') {
		choosePlan(plan);
	}
	const interval = $id('calc-payment-interval');
	expect(interval.value).toBe(period);
	// The applicant sees the period but cannot take another one: the plan is billed per its own period
	expect(interval.disabled).toBe(true);
	calculate('3000');
	window.applyCalculatedAmount();
	expect(sent()[2]).toBe(amount);
});

describe('no going on without a usable amount', () => {
	test.each([
		['', 'Please enter an amount.'],
		['abc', 'Please enter an amount.'],
		['0', 'This amount is too low.'],
		['-15', 'This amount is too low.'],
		['9.99', 'This amount is too low.']
	])('an own amount of "%s"', (text, reason) => {
		chooseType('One');
		chooseOwn();
		typeInto('custom_contribution_fee', text);
		expect(stoppedBy()).toBe(`${reason} The minimum amount is € 10,00.`);
	});

	test('the minimum itself is enough, and the message goes away', () => {
		chooseType('One');
		chooseOwn();
		expect(stoppedBy()).toContain('Please enter an amount.');
		typeInto('custom_contribution_fee', '10');
		expect($id('amount_error').classList.contains('hidden')).toBe(true);
		expect(stoppedBy()).toBeNull();
	});

	test('the field names the minimum of the chosen plan', () => {
		chooseType('One');
		expect($id('custom-amount-hint').textContent.replace(/\s+/g, ' ')).toBe('The minimum amount is € 10,00.');
		expect($id('custom_contribution_fee').min).toBe('10');
	});

	test('a calculated amount that was not applied, or belongs to another income', () => {
		chooseType('Several');
		choosePlan('Income plan');
		calculate('3000');
		expect(stoppedBy()).toContain('Enter your income and choose "Use This Amount".');
		window.applyCalculatedAmount();
		expect($id('amount_error').classList.contains('hidden')).toBe(true);
		expect(stoppedBy()).toBeNull();
		calculate('4000');
		expect(stoppedBy()).toContain('Enter your income and choose "Use This Amount".');
	});

	test('no type, and a type without a plan', () => {
		expect(app.state.get('custom_contribution_fee')).toBeNull();
		expect(stoppedBy()).toBe('Please select a membership type');
		chooseType('Several');
		expect(stoppedBy()).toBe('Please select a payment plan');
	});

	test('a free plan needs no amount', () => {
		chooseType('Free');
		expect(sent()).toEqual(['Free', 'Free plan', 0, false]);
		expect($id('selected_dues_schedule').value).toBe('Free plan');
		expect(stoppedBy()).toBeNull();
	});

	test('a fixed price below the minimum stops here, not at the end', () => {
		chooseType('Cheap');
		expect(stoppedBy()).toBe(
			'The price of this payment plan is below the minimum. Please choose another plan, or contact us.'
		);
		app.state.get('plan').lowest = 5;
		expect(stoppedBy()).toBeNull();
	});
});

describe('the calculator on the page', () => {
	const NOT_POSSIBLE =
		'The calculator cannot be used for this payment plan. Please choose another plan, or contact us.';
	const isShown = (id) => $id(id).closest('[style*="display: none"]') === null;

	test('a plan with a period that the calculator does not know says so and stops', () => {
		chooseType('Week');
		expect(isShown('calculator-not-possible')).toBe(true);
		expect($id('calculator-not-possible').textContent.trim()).toBe(NOT_POSSIBLE);
		expect(isShown('calc-monthly-income')).toBe(false);
		expect(isShown('payment-plan-details')).toBe(false); // "Use the calculator below"
		expect(stoppedBy()).toBe(NOT_POSSIBLE);
		expect(sent()[2]).toBe(0);
	});

	test('a weekly plan with an amount to choose does not need it', () => {
		chooseType('WeekFlex');
		expect(stoppedBy()).toBeNull();
	});

	test('a plan with another period calculates again', () => {
		chooseType('Periods');
		choosePlan('Income plan');
		calculate('3000');
		choosePlan('Monthly plan');
		expect($id('calc-suggested-amount').textContent).toBe('€15.00');
		window.applyCalculatedAmount();
		expect(sent()[2]).toBe(15);
	});

	test('another plan makes it usable again', () => {
		chooseType('Periods');
		choosePlan('Two months');
		expect(stoppedBy()).toBe(NOT_POSSIBLE);
		choosePlan('Monthly plan');
		expect(isShown('calculator-not-possible')).toBe(false);
		expect(isShown('payment-plan-details')).toBe(true);
		calculate('3000');
		window.applyCalculatedAmount();
		expect(sent()[2]).toBe(15);
		expect(stoppedBy()).toBeNull();
	});

	test('it does not come up over a plan that was chosen right after', () => {
		chooseType('Several');
		pick('input[name="schedule_selection"][value="Income plan"]'); // the arrow keys pass over it
		pick('input[name="schedule_selection"][value="Fixed plan"]');
		jest.runAllTimers();
		expect(isShown('income-calculator')).toBe(false);
	});

	test('coming back to the plan calculates again from the income that is still there', () => {
		chooseType('Several');
		choosePlan('Income plan');
		calculate('3000');
		choosePlan('Fixed plan');
		choosePlan('Income plan');
		expect($id('calc-monthly-income').value).toBe('3000');
		expect(isShown('apply-calculated-amount')).toBe(true);
		expect(sent()[2]).toBe(0);
		window.applyCalculatedAmount();
		expect(sent()[2]).toBe(180);
	});
});

describe('another choice clears the amount', () => {
	function ownAmount() {
		chooseType('Several');
		choosePlan('Flex plan');
		chooseOwn();
		typeInto('custom_contribution_fee', '15');
	}
	function incomeAmount() {
		chooseType('Several');
		choosePlan('Income plan');
		calculate('3000');
		window.applyCalculatedAmount();
	}

	test.each([
		['an own amount', ownAmount],
		['a calculated amount', incomeAmount]
	])('%s', (_name, start) => {
		start();
		choosePlan('Fixed plan');
		expect(sent()).toEqual(['Several', 'Fixed plan', 25, false]);

		start();
		chooseType('One');
		expect(sent()).toEqual(['One', 'Flex plan', 20, false]);

		start();
		choosePlan('Flex plan'); // starts with its suggested amount
		choosePlan('Income plan');
		expect(sent()).toEqual(['Several', 'Income plan', 0, false]);
		choosePlan('Flex plan');
		chooseOwn();
		expect($id('custom_contribution_fee').value).toBe('');
		expect(sent()[2]).toBe(0);
	});

	test('a type of which no plan is chosen yet is not sent as the type before it', () => {
		chooseType('One');
		chooseOwn();
		typeInto('custom_contribution_fee', '15');
		answers.held = true; // the plans of the new type are not on the page yet
		chooseType('Several');
		expect(sent()).toEqual(['Several', '', 0, false]);
		expect($id('selected_dues_schedule').value).toBe('');
		expect(stoppedBy()).toBe('Please select a payment plan');
		expect($id('custom-contribution').style.display).toBe('none');
		expect($id('payment-plan-details').style.display).toBe('none');
	});

	test('a suggested amount after an own amount', () => {
		chooseType('One');
		chooseOwn();
		typeInto('custom_contribution_fee', '15');
		pick('input[data-multiplier="1"]');
		expect(sent()).toEqual(['One', 'Flex plan', 20, false]);
		chooseOwn();
		expect($id('custom_contribution_fee').value).toBe('');
	});

	test('the plans of a type that is no longer chosen are ignored', () => {
		answers.held = true;
		chooseType('One');
		chooseType('Free');
		answers[1]();
		answers[0]();
		expect(sent()).toEqual(['Free', 'Free plan', 0, false]);
	});
});

test('a draft brings back neither the amount nor its plan', () => {
	const written = [];
	const jquery = global.$;
	// Mock justified: the setup's $ has no DOM; only which fields are filled matters here.
	global.$ = (selector) => {
		written.push(selector);
		return { length: 0, trigger() {} };
	};
	try {
		app.populateFormWithData({
			first_name: 'Anna',
			membership_type: 'One',
			selected_membership_type: 'One',
			selected_dues_schedule: 'Flex plan',
			custom_contribution_fee: 15,
			uses_custom_amount: true,
			plan: { mode: 'Fixed' }
		});
		jest.runAllTimers();
	} finally {
		global.$ = jquery;
	}
	expect(app.state.get('first_name')).toBe('Anna');
	expect(written.join()).not.toMatch(/contribution|membership|schedule/);
	expect(sent().slice(2)).toEqual([0, false]);
	expect(stoppedBy()).toBe('Please select a membership type');
});

test('a refusal by the server is shown in words', async () => {
	const jquery = global.$;
	// Mock justified: $.ajax is the network.
	global.$ = {
		ajax: ({ success }) => success({ message: { success: false, error: { message: 'This amount is too low.' } } })
	};
	try {
		await expect(app.apiService.submitApplication({})).rejects.toThrow('This amount is too low.');
	} finally {
		global.$ = jquery;
	}
});
