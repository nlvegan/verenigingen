// The application record is read-only (#1765); its actions live here. An Unconfirmed application offers
// staff "Resend confirmation link" and "Manually confirm" (#4248); the others open the review page (#4247).
// The server decides who may act: these buttons only save a staff member the trip, and every message from
// the server goes through frappe.utils.escape_html before it is shown.
const REVIEW_API = 'verenigingen.api.membership_application_review.';
const STAFF_ROLES = ['System Manager', 'Verenigingen Administrator', 'Verenigingen Staff'];

frappe.ui.form.on('Membership Application Submission', {
	refresh(frm) {
		if (frm.is_new()) {
			return;
		}
		if (frm.doc.status === 'Pending Review') {
			frm.add_custom_button(__('Open on review page'), () => {
				frappe.route_options = { application: frm.doc.name };
				frappe.set_route('membership-application-review');
			});
		}
		if (frm.doc.status === 'Unconfirmed' && frappe.user_roles.some((role) => STAFF_ROLES.includes(role))) {
			frm.add_custom_button(__('Resend confirmation link'), () => resend_confirmation(frm), __('Actions'));
			frm.add_custom_button(__('Manually confirm'), () => confirm_manually(frm), __('Actions'));
		}
	}
});

function show_result(frm, response) {
	const result = response.message || {};
	frappe.msgprint({
		title: result.success ? __('Done') : __('Not done'),
		message: frappe.utils.escape_html(result.message || ''),
		indicator: result.success ? 'green' : 'orange'
	});
	frm.reload_doc();
}

function resend_confirmation(frm) {
	frappe.confirm(__('Send the confirmation link to the applicant again?'), () => {
		frappe.call({
			method: `${REVIEW_API}resend_application_confirmation`,
			args: { application_name: frm.doc.name },
			callback: (response) => show_result(frm, response)
		});
	});
}

function confirm_manually(frm) {
	frappe.prompt(
		[
			{
				fieldname: 'reason',
				fieldtype: 'Small Text',
				label: __('Reason'),
				description: __('Why is this application confirmed without the applicant clicking the link?'),
				reqd: 1
			}
		],
		(values) => {
			frappe.call({
				method: `${REVIEW_API}confirm_application_manually`,
				args: { application_name: frm.doc.name, reason: values.reason },
				callback: (response) => show_result(frm, response)
			});
		},
		__('Confirm without email proof'),
		__('Confirm')
	);
}
