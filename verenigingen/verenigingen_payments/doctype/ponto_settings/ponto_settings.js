// Copyright (c) 2025, Vegan Netwerk Nederland and contributors
// For license information, please see license.txt

frappe.ui.form.on('Ponto Settings', {
	refresh(frm) {
		// Guard against undefined doc (can happen during singleton initialization)
		if (!frm.doc) {
			return;
		}

		verenigingen.suppressPasswordAutofill(frm, [
			'sandbox_client_secret',
			'production_client_secret',
			'ibanity_client_secret',
			'ibanity_key_passphrase',
			'signature_key_passphrase'
		]);

		// The two private keys are Password fields (stored encrypted, never returned by a read).
		// They are hidden because a single-line password input cannot take a multi-line PEM, so
		// they are set through a dialog with a multi-line field (as MijnRood Sync Settings does).
		if (frm.doc.use_ibanity_mtls && frm.perm && frm.perm[0] && frm.perm[0].write) {
			[
				['ibanity_private_key', __('Set Private Key')],
				['signature_private_key', __('Set Signature Private Key')]
			].forEach(([fieldname, label]) => {
				const state = frm.doc[fieldname] ? __('set') : __('not set');
				frm.add_custom_button(
					`${label} (${state})`,
					() => frm.events.open_private_key_dialog(frm, fieldname, label),
					__('mTLS Keys')
				);
			});
		}

		// Add custom button for fetching accounts
		if (!frm.is_new()) {
			frm.add_custom_button(__('Test Connection'), () => {
				frm.call({
					method: 'test_connection',
					doc: frm.doc,
					freeze: true,
					freeze_message: __('Testing Ponto connection...'),
					callback(r) {
						if (r.message) {
							if (r.message.success) {
								frappe.msgprint({
									title: __('Connection Successful'),
									indicator: 'green',
									message: __('{0}<br>Accounts found: {1}', [
										r.message.message,
										r.message.accounts_found
									])
								});
							} else {
								frappe.msgprint({
									title: __('Connection Failed'),
									indicator: 'red',
									message: r.message.message
								});
							}
						}
					}
				});
			});

			// Update Ibanity authorization status if mTLS is enabled
			if (frm.doc.use_ibanity_mtls) {
				frm.trigger('update_ibanity_authorization_status');
			}
		}
	},

	use_ibanity_mtls(frm) {
		// Re-render so the key buttons follow the checkbox; refresh also updates the authorization status
		frm.refresh();
	},

	open_private_key_dialog(frm, fieldname, title) {
		const d = new frappe.ui.Dialog({
			title,
			fields: [
				{
					fieldname: 'pem',
					fieldtype: 'Code',
					label: __('Private Key (PEM)'),
					options: 'Text',
					description: __(
						'Paste the full key including the -----BEGIN ... KEY----- and -----END ... KEY----- lines. Leave empty to remove the stored key'
					)
				}
			],
			primary_action_label: __('Set Key'),
			primary_action(values) {
				const pem = (values.pem || '').trim();
				const apply = (value, message) => {
					frm.set_value(fieldname, value);
					frm.dirty();
					d.hide();
					frappe.show_alert({ message, indicator: 'green' });
				};
				if (!pem) {
					// An empty submit removes the stored key, after an explicit confirmation.
					frappe.confirm(__('Remove the stored key? mTLS will not work until a new key is set.'), () =>
						apply('', __('Key removed. Save the document to apply.'))
					);
					return;
				}
				if (!pem.startsWith('-----BEGIN ')) {
					frappe.msgprint({
						title: __('Invalid Key'),
						indicator: 'red',
						message: __("Key must start with '-----BEGIN ... KEY-----'")
					});
					return;
				}
				apply(pem, __('Key set. Save the document to store it encrypted.'));
			}
		});
		d.show();
	},

	update_ibanity_authorization_status(frm) {
		// Guard: Check if form and field are available
		if (!frm.doc || !frm.fields_dict || !frm.fields_dict.ibanity_authorization_status) {
			return;
		}

		// Check and display Ibanity authorization status
		frappe.call({
			method: 'verenigingen.verenigingen_payments.ponto.api.oauth2_callback.check_authorization_status',
			callback(r) {
				// Guard: Verify form is still valid when callback fires
				if (
					!frm.doc ||
					!frm.fields_dict ||
					!frm.fields_dict.ibanity_authorization_status ||
					!frm.fields_dict.ibanity_authorization_status.$wrapper
				) {
					return;
				}

				if (r.message) {
					let status_html = '';
					if (r.message.is_authorized) {
						status_html = `
							<div class="alert alert-success" role="alert">
								<strong>${__('Authorized')}</strong> - Ponto Connect is ready for payment initiation.
							</div>
						`;
					} else if (r.message.error) {
						// The check itself failed (e.g. mTLS is on but the certificate or key is unusable):
						// say why instead of inviting a pointless re-authorization. Escaped: it is rendered as HTML.
						status_html = `
							<div class="alert alert-danger" role="alert">
								<strong>${__('Cannot check authorization')}</strong> - ${frappe.utils.escape_html(r.message.error)}
							</div>
						`;
					} else {
						status_html = `
							<div class="alert alert-warning" role="alert">
								<strong>${__('Not Authorized')}</strong> - Click "Authorize with Ibanity" to enable payment initiation.
							</div>
						`;
					}
					frm.fields_dict.ibanity_authorization_status.$wrapper.html(status_html);
				}
			},
			error() {
				// Silently handle errors - the status field will just not be updated
				// This prevents console errors when authorization check fails
			}
		});
	},

	authorize_ibanity_button(frm) {
		// Called when the "Authorize with Ibanity" button is clicked
		// Open window immediately to avoid popup blocker, then set location after API call
		const authWindow = window.open('', '_blank');

		frappe.call({
			method: 'verenigingen.verenigingen_payments.ponto.api.oauth2_callback.get_authorization_url',
			freeze: true,
			freeze_message: __('Generating authorization URL...'),
			callback(r) {
				if (r.message && r.message.success) {
					// Navigate the already-opened window to the authorization URL
					authWindow.location.href = r.message.authorization_url;
				} else {
					// Close the blank window on error
					authWindow.close();
					frappe.msgprint({
						title: __('Error'),
						indicator: 'red',
						message: r.message ? r.message.error : __('Failed to get authorization URL')
					});
				}
			},
			error() {
				// Close the blank window on error
				authWindow.close();
				frappe.msgprint({
					title: __('Error'),
					indicator: 'red',
					message: __('Failed to connect to server')
				});
			}
		});
	},

	fetch_accounts_button(frm) {
		// Called when the "Fetch Accounts from Ponto" button is clicked
		frm.call({
			method: 'fetch_ponto_accounts',
			doc: frm.doc,
			freeze: true,
			freeze_message: __('Fetching accounts from Ponto...'),
			callback(r) {
				if (r.message && r.message.success && frm.doc) {
					// Reload the form to show the new mappings
					frm.reload_doc();
				}
			}
		});
	},

	trigger_sync_button(frm) {
		// Called when the "Import Transactions" button is clicked
		frm.call({
			method: 'trigger_manual_sync',
			doc: frm.doc,
			freeze: true,
			freeze_message: __('Importing transactions from Ponto...'),
			callback(r) {
				if (r.message && r.message.success && frm.doc) {
					// Reload the form to show updated last_sync_time
					frm.reload_doc();
				}
			}
		});
	},

	refresh_status_button(frm) {
		// Called when the "Refresh Status from Ponto" button is clicked
		if (!verenigingen.utils.requireSavedForm(frm)) {
			return;
		}
		frm.call({
			method: 'refresh_user_info',
			doc: frm.doc,
			freeze: true,
			freeze_message: __('Fetching status from Ponto...'),
			callback(r) {
				if (r.message && r.message.success && frm.doc) {
					// Reload the form to show updated activation status
					frm.reload_doc();
				}
			}
		});
	},

	sandbox_mode(frm) {
		// Clear token cache when switching environments
		// The form will show/hide the appropriate credential sections automatically
		if (frm.doc) {
			frm.trigger('refresh');
		}
	}
});

// Child table events for Ponto Bank Account Mapping
frappe.ui.form.on('Ponto Bank Account Mapping', {
	bank_account(frm, cdt, cdn) {
		// When a bank account is selected, mark the form as dirty
		frm.dirty();
	},

	enabled(frm, cdt, cdn) {
		// When enabled/disabled changes, mark the form as dirty
		frm.dirty();
	}
});
