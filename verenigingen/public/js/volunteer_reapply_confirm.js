/* Confirm button of a dormant volunteer's re-application (#3067). The server stays the authority. */
(function () {
	const CONFIRM = 'verenigingen.api.volunteer_application.confirm_volunteer_reapplication';

	function responseOf(data) {
		const message = data && data.message;
		if (message && typeof message === 'object' && 'success' in message && typeof message.message === 'string') {
			return message;
		}
		return { success: false, message: __('Something went wrong. Please try again later.') };
	}

	frappe.ready(() => {
		const form = document.getElementById('confirm-form');
		if (!form) {
			return;
		}
		form.addEventListener('submit', (event) => {
			event.preventDefault();
			const button = document.getElementById('confirm-button');
			const result = document.getElementById('confirm-result');
			button.disabled = true;
			frappe.call({
				method: CONFIRM,
				type: 'POST',
				args: { request: form.dataset.request, token: form.dataset.token },
				// `always` runs on every outcome (a 429 or 5xx too), so the button is never left disabled.
				always: (data) => {
					const response = responseOf(data);
					result.textContent = response.message;
					if (response.success) {
						form.style.display = 'none';
					} else {
						button.disabled = false;
					}
				}
			});
		});
	});
})();
