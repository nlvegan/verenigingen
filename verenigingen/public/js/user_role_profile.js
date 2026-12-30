/**
 * @fileoverview User form: recalculate the role profile of this account (administrators only)
 *
 * Administrator roles are never given by an automatic change; the ToDo that administrators get points
 * at this button. It first asks the server what the recalculation would do (a dry run), shows that in
 * the confirmation, and then gives exactly the administrator profiles it showed, for the Member record
 * it showed. The server checks the session again and refuses a profile that is no longer derived or an
 * account that now has another Member record. Every value is escaped; what the
 * button reports afterwards is worded by the server.
 */
(function () {
	const METHOD = 'verenigingen.services.member.account.user_role_profile_calculator.recalculate_user_role_profile';
	const FAILED = { message: __('The role profile could not be recalculated.'), indicator: 'red' };
	const esc = (value) => frappe.utils.escape_html(value || '');
	const escList = (items) => (items || []).map(esc).join(', ');

	function profileItem(item) {
		const sources = (item.sources || []).map((source) => source.text).join('; ');
		const lines = [
			`<b>${esc(item.profile)}</b>: ${escList(item.roles)}`,
			sources ? `${__('Comes from')}: ${esc(sources)}` : __('Where it comes from could not be determined.'),
			`${__('Member record')}: ${esc(item.member)}, ${esc(item.member_name)}, ${esc(item.member_email) || __('no e-mail address')}`
		];
		if (item.warning) {
			lines.push(`<b>${esc(item.warning)}</b>`);
		}
		return `<li>${lines.join('<br>')}</li>`;
	}

	function confirmation(frm, preview) {
		const who = `${esc(frm.doc.full_name || frm.doc.name)} (${esc(frm.doc.name)})`;
		const admin = preview.admin_roles || {};
		const parts = [__('Recalculate the role profile of {0}?', [who])];
		const lists = [
			[__('Role profiles that will be added'), preview.profiles_added],
			[__('Role profiles that will be removed'), preview.profiles_removed],
			[__('Administrator roles that will be given'), admin.added],
			[__('Administrator roles that will be taken away'), admin.removed]
		];
		lists.forEach(([label, items]) => {
			if ((items || []).length) {
				parts.push(`${label}: ${escList(items)}`);
			}
		});
		const items = (preview.admin_profiles || []).map(profileItem).join('');
		return parts.join('<br>') + (items ? `<ul>${items}</ul>` : '');
	}

	function report(feedback) {
		frappe.show_alert({ message: feedback.message, indicator: feedback.indicator });
	}

	function grant(frm, preview) {
		frappe.call({
			method: METHOD,
			args: {
				user: frm.doc.name,
				grant_profiles: (preview.admin_profiles || []).map((item) => item.profile),
				member: preview.member
			},
			freeze: true,
			callback: (r) => {
				report((r.message || {}).feedback || FAILED);
				frm.reload_doc();
			}
		});
	}

	frappe.ui.form.on('User', {
		refresh(frm) {
			if (frm.is_new() || !frappe.user.has_role(['System Manager', 'Verenigingen Administrator'])) {
				return;
			}
			frm.add_custom_button(__('Recalculate role profile'), () => {
				frappe.call({
					method: METHOD,
					args: { user: frm.doc.name, dry_run: 1 },
					freeze: true,
					callback: (r) => {
						const preview = r.message || {};
						if (!preview.success || preview.skipped || !preview.changed) {
							report(preview.feedback || FAILED);
							return;
						}
						frappe.confirm(confirmation(frm, preview), () => grant(frm, preview));
					}
				});
			});
		}
	});
})();
