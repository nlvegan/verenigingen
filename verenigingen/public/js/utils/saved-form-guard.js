/**
 * Saved-form guard for buttons whose server action works on the STORED document.
 *
 * Such an action reloads the saved row before it decides or writes, so anything typed into the
 * form and not yet saved would be dropped (and the reload would clear it from the screen). A button
 * handler calls this first and stops when it returns false, before any confirm dialog or call.
 *
 * Usage: if (!verenigingen.utils.requireSavedForm(frm)) return;
 */
frappe.provide('verenigingen.utils');

verenigingen.utils.requireSavedForm = function (frm) {
	if (!frm.is_dirty()) {
		return true;
	}
	frappe.msgprint({
		title: __('Save first'),
		message: __('This action works on the saved document. Save the form first, then try again.'),
		indicator: 'orange'
	});
	return false;
};
