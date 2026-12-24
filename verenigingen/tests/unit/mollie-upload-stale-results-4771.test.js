/**
 * @fileoverview Mollie bulk payment and subscription recreation pages: the rows of an earlier file
 * may not stay usable once another file is selected or its validation fails (issue #4771).
 *
 * The server refuses a file with a repeated column, but the page kept the table and the button of
 * the file before it, so the create call could still be made with those rows. The shipped template
 * is used as it is: its markup (without Jinja) in jsdom and its own <script>; only frappe.* and
 * FileReader are stubbed.
 */

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const PAGES = path.join(__dirname, '../../templates/pages');

const PAGE_CASES = [
	{
		page: 'mollie_bulk_payment_creation',
		validate: 'validate_csv_members',
		create: 'create_bulk_payments',
		createBtn: 'create_payments_btn',
		checkbox: '.payment-checkbox',
		sentRows: (args) => JSON.parse(args.payments_json)
	},
	{
		page: 'mollie_subscription_recreation',
		validate: 'parse_and_validate_csv',
		create: 'recreate_subscriptions',
		createBtn: 'recreate_btn',
		checkbox: '.sub-checkbox',
		sentRows: (args) => JSON.parse(Buffer.from(args.subscriptions_data, 'base64').toString())
	}
];

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
const el = (id) => document.getElementById(id);

function openPage(page) {
	const html = fs.readFileSync(path.join(PAGES, `${page}.html`), 'utf8');
	const parsed = new DOMParser().parseFromString(html, 'text/html'); // does not run the script
	const script = parsed.querySelector('script:not([src])').textContent;
	parsed.querySelectorAll('script, style').forEach((node) => node.remove());
	const jinja = /\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}/g;
	// A fresh body: listeners of the page before this one go with its elements.
	document.body.innerHTML = parsed.body.innerHTML.replace(jinja, '');
	Element.prototype.scrollIntoView = () => {};

	const calls = []; // each frappe.call, answered by the test: calls[i].answer(message) or .fail(error)
	const readers = []; // each FileReader, finished by the test: readers[i].finish()
	const msgprints = [];
	const confirms = { held: false, yes: [] }; // held: the dialog stays open until the test calls yes[i]()
	const frappe = {
		utils: { escape_html: (t) => String(t).replace(/&/g, '&amp;').replace(/</g, '&lt;') },
		msgprint: (o) => msgprints.push(o.message),
		confirm: (message, yes) => (confirms.held ? confirms.yes.push(yes) : yes()),
		show_alert: () => {},
		call: ({ method, args }) =>
			new Promise((resolve, reject) => {
				calls.push({
					method: method.split('.').pop(),
					args,
					answer: async (message) => (resolve({ message }), flush()),
					fail: async () => (reject(new Error('request failed')), flush())
				});
			})
	};
	class StubFileReader {
		readAsText(file) {
			readers.push({
				finish: () => this.onload({ target: { result: file.content } }),
				fail: () => this.onerror && this.onerror(new Event('error'))
			});
		}
	}
	const verenigingen = { utils: { parseLocalDate: () => null } };
	const quiet = { log: () => {} };
	vm.compileFunction(script.replace(jinja, "''"), ['frappe', 'document', 'FileReader', 'verenigingen', 'console'])(
		frappe,
		document,
		StubFileReader,
		verenigingen,
		quiet
	);
	return { calls, readers, msgprints, confirms };
}

// Picks a file as Chromium does it: no `change` when the input still holds a file of that name.
function select(inputId, name, content = `content of ${name}`) {
	const input = el(inputId);
	if (input.value === name) return;
	let files = [{ name, content }];
	Object.defineProperty(input, 'files', { configurable: true, get: () => files });
	Object.defineProperty(input, 'value', {
		configurable: true,
		get: () => (files.length ? files[0].name : ''),
		set: () => {
			files = [];
		}
	});
	input.dispatchEvent(new Event('change'));
}

function answerWithRow(customerId) {
	const row = { customer_id: customerId, subscription_id: 's', status: 'valid', amount: 25, issues: [] };
	return { status: 'success', total_rows: 1, results: [row] };
}

const REFUSED = { status: 'error', error: "The 'amount' column occurs more than once" };

// Each page fails on one of these two fields, after the first row is in the table.
const ANSWER_WITH_A_BROKEN_SECOND_ROW = answerWithRow('cst_A');
ANSWER_WITH_A_BROKEN_SECOND_ROW.results.push({ status: 'valid', issues: 1, planned_amount: 'x' });

describe.each(PAGE_CASES)('$page: rows of an earlier file (#4771)', (c) => {
	let page;

	const selectAndRead = (name) => {
		select('csv_file', name);
		page.readers[page.readers.length - 1].finish();
	};
	const clickCreate = () => {
		// A page that is cleared has no ticked rows and a disabled button; try both ways in.
		document.querySelectorAll(c.checkbox).forEach((box) => {
			box.checked = true;
			box.dispatchEvent(new Event('change'));
		});
		el(c.createBtn).click();
		el(c.createBtn).dispatchEvent(new Event('click'));
	};
	const created = () => page.calls.filter((call) => call.method === c.create);
	const expectNothingToCreate = () => {
		expect(el('validation_table_body').children).toHaveLength(0);
		expect(el('validation_summary').textContent).toBe('');
		expect(el('validation_results_card').classList.contains('hidden')).toBe(true);
		expect(el(c.createBtn).disabled).toBe(true);
		clickCreate();
		expect(created()).toHaveLength(0);
	};
	const showFileA = async () => {
		selectAndRead('a.csv');
		el('validate_btn').click();
		await page.calls[0].answer(answerWithRow('cst_A'));
		expect(el('validation_table_body').textContent).toContain('cst_A');
	};

	beforeEach(() => {
		page = openPage(c.page);
	});

	test('control: the rows of the validated file can be created', async () => {
		await showFileA();
		expect(page.calls[0].method).toBe(c.validate);
		expect(page.calls[0].args.csv_content).toBe('content of a.csv');
		expect(el('validation_results_card').classList.contains('hidden')).toBe(false);
		clickCreate();
		expect(c.sentRows(created()[0].args)[0].customer_id).toBe('cst_A');
	});

	test('the columns that were not used are named above the table, until another file is selected (#4799)', async () => {
		selectAndRead('a.csv');
		el('validate_btn').click();
		await page.calls[0].answer({ ...answerWithRow('cst_A'), unknown_columns: ['Omschrijving', '<b>x</b>'] });
		expect(el('validation_summary').textContent).toContain('Columns that were not used: Omschrijving, <b>x</b>');

		selectAndRead('b.csv');
		expect(el('validation_summary').textContent).toBe('');
		el('validate_btn').click();
		await page.calls[1].answer({ ...answerWithRow('cst_B'), unknown_columns: [] });
		expect(el('validation_summary').textContent).toContain('Valid');
		expect(el('validation_summary').textContent).not.toContain('not used');
	});

	test('an error that names a column is escaped once (#4799)', async () => {
		selectAndRead('a.csv');
		el('validate_btn').click();
		await page.calls[0].answer({ status: 'error', error: "The column 'Amount <b> & co' is not read" });
		expect(page.msgprints).toEqual(["The column 'Amount &lt;b> &amp; co' is not read"]);
	});

	test('selecting another file clears them, before that file is read', async () => {
		await showFileA();
		el(c.createBtn).disabled = false;
		el('select_all').checked = true;
		select('csv_file', 'b.csv');
		expect(el('file-name').textContent).toContain('b.csv');
		expect(el('select_all').checked).toBe(false);
		expect(el('validate_btn').disabled).toBe(true);
		expectNothingToCreate();
		// The date field on the recreation page switches this button on again: file A may not be sent.
		el('validate_btn').disabled = false;
		el('validate_btn').click();
		expect(page.calls).toHaveLength(1);
		page.readers[1].finish();
		expect(el('validate_btn').disabled).toBe(false);
		expectNothingToCreate();
	});

	test('the corrected file can be chosen under the same name after a refusal', async () => {
		selectAndRead('a.csv');
		el('validate_btn').click();
		await page.calls[0].answer(REFUSED);
		select('csv_file', 'a.csv', 'corrected');
		expect(page.readers).toHaveLength(2);
		page.readers[1].finish();
		el('validate_btn').click();
		expect(page.calls[1].args.csv_content).toBe('corrected');
	});

	test('a change without a file keeps the earlier file', async () => {
		await showFileA();
		el('csv_file').dispatchEvent(new Event('change'));
		expect(page.readers).toHaveLength(1);
		expect(el('file-name').textContent).toContain('a.csv');
		expect(el('validation_table_body').textContent).toContain('cst_A');
	});

	test('a file that cannot be read is reported and can be chosen again', async () => {
		await showFileA();
		select('csv_file', 'b.csv');
		page.readers[1].fail();
		expect(page.msgprints).toHaveLength(1);
		expect(page.msgprints[0]).toContain('b.csv');
		expect(el('file-name').classList.contains('hidden')).toBe(true);
		expect(el('drop-text').classList.contains('hidden')).toBe(false);
		expect(el('validate_btn').disabled).toBe(true);
		expectNothingToCreate();
		// No file is selected now, so the message about a wrong extension names none.
		page.msgprints.length = 0;
		select('csv_file', 'c.xlsx');
		expect(page.msgprints).toEqual(['Please upload a CSV file.']);

		selectAndRead('b.csv');
		expect(el('file-name').classList.contains('hidden')).toBe(false);
		el('validate_btn').click();
		expect(page.calls[1].args.csv_content).toBe('content of b.csv');
	});

	test('a read error of an earlier file is ignored', () => {
		select('csv_file', 'a.csv');
		selectAndRead('b.csv');
		page.readers[0].fail();
		expect(page.msgprints).toEqual([]);
		expect(el('file-name').textContent).toContain('b.csv');
		expect(el('validate_btn').disabled).toBe(false);
	});

	test('only the ticked rows are sent', async () => {
		selectAndRead('a.csv');
		el('validate_btn').click();
		const answer = answerWithRow('cst_1');
		// The first row is an error: it has no box, so a box is not at the index of its row.
		answer.results.unshift({ ...answer.results[0], customer_id: 'cst_0', status: 'error' });
		answer.results.push(...['cst_2', 'cst_3'].map((id) => ({ ...answer.results[1], customer_id: id })));
		await page.calls[0].answer(answer);
		const boxes = document.querySelectorAll(c.checkbox);
		expect(boxes).toHaveLength(3);
		boxes.forEach((box, i) => {
			box.checked = i !== 1;
			box.dispatchEvent(new Event('change'));
		});
		el(c.createBtn).click();
		expect(created()).toHaveLength(1);
		expect(c.sentRows(created()[0].args).map((row) => row.customer_id)).toEqual(['cst_1', 'cst_3']);
	});

	test.each([
		['another file was selected', 0, () => select('csv_file', 'b.csv')],
		['nothing else was selected', 1, () => {}]
	])('a confirmation given after %s sends %i create call(s)', async (label, sent, meanwhile) => {
		page.confirms.held = true;
		await showFileA();
		document.querySelector(c.checkbox).checked = true;
		document.querySelector(c.checkbox).dispatchEvent(new Event('change'));
		el(c.createBtn).click();
		expect(page.confirms.yes).toHaveLength(1);
		expect(created()).toHaveLength(0);
		meanwhile();
		page.confirms.yes[0]();
		expect(created()).toHaveLength(sent);
	});

	test('a file that is refused as not a CSV leaves the selected file as it is', async () => {
		await showFileA();
		select('csv_file', 'b.xlsx');
		expect(page.msgprints).toEqual(['Please upload a CSV file. Still selected: a.csv']);
		expect(el('file-name').textContent).toContain('a.csv');
		expect(el('validation_table_body').textContent).toContain('cst_A');
	});

	test.each([
		['the server refuses the file', (call) => call.answer(REFUSED)],
		['the request fails', (call) => call.fail()],
		['the answer has no rows', (call) => call.answer({ status: 'success' })],
		['the table breaks off', (call) => call.answer(ANSWER_WITH_A_BROKEN_SECOND_ROW)]
	])('validating again clears them when %s', async (label, reply) => {
		await showFileA();
		el('validate_btn').click();
		// Also while the answer is awaited.
		expectNothingToCreate();
		await reply(page.calls[1]);
		expect(page.msgprints.length).toBeGreaterThan(0);
		expectNothingToCreate();
		expect(el('validate_btn').disabled).toBe(false);
		expect(el('validate_spinner').classList.contains('hidden')).toBe(true);
	});

	test.each([
		['rows', (call) => call.answer(answerWithRow('cst_A'))],
		['a refusal', (call) => call.answer(REFUSED)],
		['a failed request', (call) => call.fail()]
	])('a late answer for the earlier file is ignored: %s', async (label, reply) => {
		selectAndRead('a.csv');
		el('validate_btn').click();
		selectAndRead('b.csv');
		expect(el('validate_spinner').classList.contains('hidden')).toBe(true);
		el('validate_btn').click();
		expect(page.calls[1].args.csv_content).toBe('content of b.csv');

		await reply(page.calls[0]);
		expect(page.msgprints).toEqual([]);
		expect(el('validate_btn').disabled).toBe(true); // file B is still being validated
		expect(el('validate_spinner').classList.contains('hidden')).toBe(false);
		expectNothingToCreate();
		page.msgprints.length = 0;

		await page.calls[1].answer(answerWithRow('cst_B'));
		expect(el('validation_table_body').textContent).toContain('cst_B');
		clickCreate();
		expect(created().map((call) => c.sentRows(call.args)[0].customer_id)).not.toContain('cst_A');
		expect(created().length).toBeGreaterThan(0);
	});

	test('a file that is read late does not replace the file selected after it', async () => {
		select('csv_file', 'a.csv');
		select('csv_file', 'b.csv');
		page.readers[1].finish();
		page.readers[0].finish();
		expect(el('file-name').textContent).toContain('b.csv');
		el('validate_btn').click();
		expect(page.calls[0].args.csv_content).toBe('content of b.csv');
	});

	test('a create call that ends after another file was selected does not enable the button', async () => {
		await showFileA();
		clickCreate();
		selectAndRead('b.csv');
		await created()[0].answer({ status: 'error', error: 'x' });
		expect(el(c.createBtn).disabled).toBe(true);
	});
});

test('mollie_subscription_recreation: a new planned date during a validation starts a run of its own (#4771)', async () => {
	const page = openPage('mollie_subscription_recreation');
	select('csv_file', 'a.csv');
	page.readers[0].finish();
	el('validate_btn').click();
	el('planned_date').value = '2027-02-01';
	el('planned_date').dispatchEvent(new Event('change'));
	el('validate_btn').click();
	expect(page.calls[1].args.planned_next_invoice_date).toBe('2027-02-01');

	await page.calls[1].answer(answerWithRow('cst_new_date'));
	await page.calls[0].answer(answerWithRow('cst_old_date'));
	expect(el('validation_table_body').textContent).toContain('cst_new_date');
	expect(el('validation_table_body').textContent).not.toContain('cst_old_date');
});

describe('mollie_subscription_recreation: export of an earlier file (#4771)', () => {
	const EXPORTED = { status: 'success', csv_content: 'customer_id\ncst_A', subscription_count: 1, customer_count: 1 };
	let page;

	const selectAndRead = (name) => {
		select('export_csv_file', name);
		page.readers[page.readers.length - 1].finish();
	};
	const expectNoExport = () => {
		expect(el('export_csv_output').value).toBe('');
		expect(el('export_summary').textContent).toBe('');
		expect(el('export_results').classList.contains('hidden')).toBe(true);
	};

	beforeEach(async () => {
		page = openPage('mollie_subscription_recreation');
		selectAndRead('a.csv');
		el('export_btn').click();
	});

	test('control: the export is shown and the spinner stops', async () => {
		await page.calls[0].answer(EXPORTED);
		expect(el('export_csv_output').value).toContain('cst_A');
		expect(el('export_results').classList.contains('hidden')).toBe(false);
		expect(el('export_spinner').classList.contains('hidden')).toBe(true);
	});

	test('the corrected file can be chosen under the same name after a refusal', async () => {
		await page.calls[0].answer(REFUSED);
		select('export_csv_file', 'a.csv', 'corrected');
		expect(page.readers).toHaveLength(2);
		page.readers[1].finish();
		el('export_btn').click();
		expect(page.calls[1].args.customer_ids_csv).toBe('corrected');
	});

	test('a wrong extension or an empty change keeps the earlier file and its export', async () => {
		await page.calls[0].answer(EXPORTED);
		el('export_csv_file').dispatchEvent(new Event('change'));
		expect(page.msgprints).toEqual([]);
		select('export_csv_file', 'b.xlsx');
		expect(page.msgprints).toEqual(['Please upload a CSV file. Still selected: a.csv']);
		expect(el('export_csv_output').value).toContain('cst_A');
	});

	test('a file that cannot be read is reported and can be chosen again', async () => {
		await page.calls[0].answer(EXPORTED);
		select('export_csv_file', 'b.csv');
		select('export_csv_file', 'c.csv');
		page.readers[1].fail();
		expect(page.msgprints).toEqual([]);
		page.readers[2].fail();
		expect(page.msgprints).toHaveLength(1);
		expect(page.msgprints[0]).toContain('c.csv');
		expect(el('export-file-name').classList.contains('hidden')).toBe(true);
		expect(el('export-drop-text').classList.contains('hidden')).toBe(false);
		expect(el('export_btn').disabled).toBe(true);
		expectNoExport();
		selectAndRead('c.csv');
		expect(el('export_btn').disabled).toBe(false);
	});

	test('selecting another file clears it, before that file is read', async () => {
		await page.calls[0].answer(EXPORTED);
		select('export_csv_file', 'b.csv');
		expect(el('export-file-name').textContent).toContain('b.csv');
		expect(el('export_btn').disabled).toBe(true);
		expectNoExport();
		page.readers[1].finish();
		expect(el('export_btn').disabled).toBe(false);
	});

	test.each([
		['the server refuses the file', (call) => call.answer(REFUSED)],
		['the request fails', (call) => call.fail()]
	])('exporting again clears it when %s', async (label, reply) => {
		await page.calls[0].answer(EXPORTED);
		el('export_btn').click();
		await reply(page.calls[1]);
		expect(page.msgprints).toHaveLength(1);
		expectNoExport();
		expect(el('export_btn').disabled).toBe(false);
	});

	test.each([
		['an export', (call) => call.answer(EXPORTED)],
		['a failed request', (call) => call.fail()]
	])('a late answer for the earlier file is ignored: %s', async (label, reply) => {
		selectAndRead('b.csv');
		el('export_btn').click();
		await reply(page.calls[0]);
		expect(page.msgprints).toEqual([]);
		expectNoExport();
		expect(el('export_btn').disabled).toBe(true); // file B is still being exported
		expect(el('export_spinner').classList.contains('hidden')).toBe(false);
	});

	test('a file that is read late does not replace the file selected after it', async () => {
		select('export_csv_file', 'b.csv');
		select('export_csv_file', 'c.csv');
		page.readers[2].finish();
		page.readers[1].finish();
		el('export_btn').click();
		expect(page.calls[1].args.customer_ids_csv).toBe('content of c.csv');
	});
});
