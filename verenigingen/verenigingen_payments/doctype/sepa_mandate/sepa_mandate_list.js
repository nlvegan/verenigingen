// SEPA Mandate list: the confirmation that lets the daily job expire many ended mandates (#4905)

frappe.listview_settings['SEPA Mandate'] = {
	onload(listview) {
		const staff = ['System Manager', 'Verenigingen Administrator', 'Verenigingen Staff'];
		// The server checks this again.
		if (frappe.model.can_write('SEPA Mandate') && staff.some((role) => frappe.user.has_role(role))) {
			listview.page.add_menu_item(__('Expire Ended Mandates'), () => confirm_ended_mandates(listview));
		}
	}
};

function confirm_ended_mandates(listview) {
	const { unwrapOperationResult, getErrorMessage, escapeHtml } = verenigingen.utils;
	const api = 'verenigingen.verenigingen_payments.api.sepa_mandate_expiry';
	const show_error = (message) => frappe.msgprint(escapeHtml(getErrorMessage(message, __('That did not work.'))));
	frappe.call({
		method: `${api}.get_mandates_to_expire`,
		callback(r) {
			const result = unwrapOperationResult(r.message);
			if (!result) {
				show_error(r.message);
				return;
			}
			if (!result.mandates.length) {
				frappe.msgprint(__('No mandate is waiting: every active mandate is still valid or already confirmed.'));
				return;
			}
			const lines = result.mandates.map((mandate) => {
				const ended = __('ended on {0}', [frappe.datetime.str_to_user(mandate.expiry_date)]);
				const other = mandate.has_other ? __('there is another mandate') : __('no other mandate');
				return `<li>${escapeHtml(mandate.holder)}: ${escapeHtml(mandate.mandate_id)}, ${ended} (${other})</li>`;
			});
			frappe.confirm(
				`<p>${__('Set these {0} mandates to Expired? This cannot be undone.', [lines.length])}</p>
				<p>${__('Is an end date wrong? Choose No, and correct it in the mandate first.')}</p>
				<ul style="max-height: 50vh; overflow-y: auto">${lines.join('')}</ul>`,
				() => {
					frappe.call({
						method: `${api}.confirm_mandates_to_expire`,
						// With the dates that were shown: the server leaves out a mandate that has changed since.
						args: {
							mandates: result.mandates.map(({ name, expiry_date }) => ({ name, expiry_date }))
						},
						callback(answer) {
							const done = unwrapOperationResult(answer.message);
							if (!done) {
								show_error(answer.message);
								return;
							}
							frappe.show_alert({
								message: __('{0} mandates are being set to Expired.', [done.confirmed]),
								indicator: 'green'
							});
							if (done.left_out.length) {
								show_left_out(done.left_out, result.mandates);
							}
							listview.refresh();
						}
					});
				}
			);
		}
	});
}

function show_left_out(left_out, shown) {
	const { escapeHtml } = verenigingen.utils;
	const lines = left_out.map(({ name, reason }) => {
		const { holder, mandate_id } = shown.find((mandate) => mandate.name === name);
		return `<li>${escapeHtml(holder)}: ${escapeHtml(mandate_id)}, ${escapeHtml(reason)}</li>`;
	});
	frappe.msgprint(`<p>${__('These mandates were left out:')}</p><ul>${lines.join('')}</ul>`);
}
