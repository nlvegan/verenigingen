/**
 * @fileoverview The SEPA Payment Retry form must finish its refresh on a real frappe Form (#4733).
 *
 * It called `frm.add_field`, which frappe's Form does not have, so refresh threw before the buttons
 * were added and the history and info cards never showed. The frm below therefore has only methods
 * that exist on Form; add nothing here without checking frappe/public/js/frappe/form/form.js.
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const FORM = path.join(__dirname, '../../verenigingen_payments/doctype/sepa_payment_retry/sepa_payment_retry.js');
const STATUSES = ['Pending', 'Scheduled', 'Retried', 'Failed', 'Escalated', 'Resolved', 'Error'];
const LOG = [{ attempt_date: '2026-12-01', reason_code: 'AM04', reason_message: 'Insufficient funds' }];
const escapeHtml = (v) =>
	String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

function refreshForm(values, isNew = false) {
	let handlers;
	const buttons = [];
	const sections = [];
	const ctx = {
		frappe: {
			ui: { form: { on: (_dt, h) => (handlers = h) } },
			utils: {
				escape_html: escapeHtml,
				// as frappe.utils.get_form_link
				get_form_link: (doctype, name, html = false) => {
					const route = `/desk/${doctype.toLowerCase().replace(/ /g, '-')}/${encodeURIComponent(name)}`;
					return html ? `<a href="${route}">${escapeHtml(name)}</a>` : route;
				}
			},
			datetime: { str_to_user: (d) => d || '' }
		},
		__: (text) => text,
		Intl
	};
	vm.createContext(ctx);
	vm.runInContext(fs.readFileSync(FORM, 'utf8'), ctx);
	const dashboard = {
		visible: false,
		add_section: (html, label) => sections.push({ html, label }),
		show: () => (dashboard.visible = true)
	};
	const frm = {
		doc: { name: 'RETRY-1', retry_count: 1, original_amount: 25, ...values },
		page: { set_indicator: () => {} },
		fields_dict: {},
		dashboard,
		is_new: () => isNew,
		add_custom_button: (label) => {
			buttons.push(label);
			return { addClass: () => {} };
		}
	};
	handlers.refresh(frm);
	const body = document.createElement('div');
	body.innerHTML = sections.map((s) => s.html).join('');
	return { buttons, sections, body, dashboard };
}

describe('SEPA Payment Retry form refresh', () => {
	const cases = STATUSES.flatMap((status) => [
		[status, 'with a retry log', LOG],
		[status, 'without a retry log', []]
	]);

	// Only "Retry Now" is offered. "Cancel Retry" saved a status that does not exist, "Schedule New
	// Retry" ignored the date and reason it asked for, "Mark as Resolved" never saved.
	test.each(cases)('%s %s: shows its cards, and only a scheduled retry can be retried', (status, _label, log) => {
		const { buttons, sections, body, dashboard } = refreshForm({
			status,
			next_retry_date: '2026-12-28',
			retry_log: log
		});
		expect(buttons).toEqual(status === 'Scheduled' ? ['Retry Now'] : []);
		expect(sections.map((s) => s.label)).toEqual(log.length ? ['Retry History', null] : [null]);
		expect(body.querySelectorAll('.info-card')).toHaveLength(4);
		expect(body.querySelectorAll('.timeline-item')).toHaveLength(log.length);
		expect(dashboard.visible).toBe(true);
	});

	test('a new record has no cards and no buttons', () => {
		const { buttons, sections } = refreshForm({ status: 'Pending', retry_count: undefined }, true);
		expect({ buttons, sections }).toEqual({ buttons: [], sections: [] });
	});

	test('the member and the invoice are links that show their name', () => {
		const { body } = refreshForm({ status: 'Failed', member: 'M 1', invoice: 'SI-1' });
		const links = [...body.querySelectorAll('.member-info a')];
		expect(links.map((a) => [a.getAttribute('href'), a.textContent])).toEqual([
			['/desk/member/M%201', 'M 1'],
			['/desk/sales-invoice/SI-1', 'SI-1']
		]);
	});

	test('every value from the record is shown as text, never as markup', () => {
		const evil = (field) => `"><img src=x class="evil-${field}">`;
		const { body } = refreshForm({
			status: evil('status'),
			retry_count: evil('count'),
			member: evil('member'),
			invoice: evil('invoice'),
			next_retry_date: evil('next'),
			retry_log: [
				{
					attempt_date: evil('attempt'),
					reason_code: evil('code'),
					reason_message: evil('message'),
					scheduled_retry: evil('scheduled')
				}
			]
		});
		expect(body.querySelectorAll('img')).toHaveLength(0);
		for (const field of [
			'status',
			'count',
			'member',
			'invoice',
			'next',
			'attempt',
			'code',
			'message',
			'scheduled'
		]) {
			expect(body.textContent).toContain(evil(field));
		}
	});
});
