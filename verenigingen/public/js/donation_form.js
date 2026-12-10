/**
 * @fileoverview Public Donation Form Frontend Controller for Verenigingen Association Management
 *
 * This script manages the public-facing donation form interface, providing a multi-step
 * donation process with payment method integration, validation, and user experience
 * optimization. The form enables external supporters and members to contribute financially
 * to association activities and campaigns.
 *
 * @description Business Context:
 * The donation form is a critical component for fundraising activities, enabling the
 * association to collect financial contributions from supporters, members, and the
 * general public. It supports various donation types, payment methods, and provides
 * proper receipting for tax deduction purposes (ANBI compliance).
 *
 * @description Key Features:
 * - Multi-step donation workflow with progress tracking
 * - Payment method integration (SEPA, credit cards, online banking)
 * - Real-time form validation and error handling
 * - Donor information collection and management
 * - ANBI compliance for Dutch tax benefits
 * - Responsive design for mobile and desktop
 * - Integration with backend donation processing
 *
 * @description Form Workflow:
 * 1. Donation Type Selection: Choose donation purpose and amount
 * 2. Donor Information: Collect contact and personal details
 * 3. Payment Method: Select and configure payment preferences
 * 4. Additional Options: Tax receipt preferences and communication settings
 * 5. Confirmation: Review and submit donation request
 *
 * @description Integration Points:
 * - Connects to Donation DocType for record creation
 * - Integrates with payment processing systems
 * - Links to Donor management for supporter tracking
 * - Coordinates with ANBI reporting requirements
 * - Interfaces with email notification systems
 *
 * @author Verenigingen Development Team
 * @version 2025-01-13
 * @since 1.0.0
 *
 * @requires frappe - Frappe Framework client-side API (if available)
 * @requires payment-processors - External payment integration libraries
 *
 * @example
 * // Script is automatically loaded on donation form pages
 * // Initialization happens on DOMContentLoaded:
 * document.addEventListener('DOMContentLoaded', function() {
 *   // Form initialization and event binding
 * });
 */

// Global state management for donation form
window.currentStep = 1;
window.totalSteps = 5;
window.formData = {};

/**
 * Document Ready Event Handler
 *
 * Initializes the donation form when the DOM is fully loaded.
 * Sets up form validation, payment method handlers, and progress tracking.
 *
 * @description Initialization Process:
 * - Sets up progress indicator for multi-step workflow
 * - Configures form validation rules and error handling
 * - Initializes payment method selection and integration
 * - Binds event handlers for form interaction
 *
 * @example
 * // Automatically executed when page loads:
 * // - Form validation setup
 * // - Payment method configuration
 * // - Progress tracking initialization
 */
document.addEventListener('DOMContentLoaded', () => {
	// Initialize form state
	window.currentStep = 1;

	// Ensure step 1 is visible and others are hidden
	showStep(1);
	updateProgress();

	// Set up form validation
	setupFormValidation();

	// Initialize payment method handlers
	initializePaymentMethods();
});

/**
 * Advance to Next Form Step
 *
 * Validates the current step and advances to the next step in the
 * multi-step donation process. Handles data collection and special
 * step-specific logic including confirmation step population.
 *
 * @description Step Progression Logic:
 * - Validates current step data before advancing
 * - Collects and stores step data in global form state
 * - Updates progress indicator and UI state
 * - Handles special logic for confirmation step
 * - Prevents advancement if validation fails
 *
 * @throws {ValidationError} If current step validation fails
 *
 * @example
 * // Called when user clicks "Next" button:
 * // Validates step 1 data, advances to step 2
 * nextStep();
 */

// Function to convert technical interval to friendly text
// Escape server-supplied or donor-typed text interpolated into an HTML string (issue #2586).
function escapeText(value) {
	return verenigingen.utils.escapeHtml(value);
}

function getFrequencyDisplayText(interval) {
	switch (interval) {
		case '1 month':
			return 'Monthly';
		case '3 months':
			return 'Quarterly';
		case '6 months':
			return 'Semi-annually';
		// "12 months", not "1 year": Mollie's interval grammar has no year unit
		// (422 "The interval unit is invalid"), so the form never emits one.
		case '12 months':
			return 'Annually';
		default:
			return `Every ${interval}`;
	}
}

function nextStep() {
	if (validateCurrentStep()) {
		collectStepData();

		if (window.currentStep < window.totalSteps) {
			window.currentStep++;
			showStep(window.currentStep);
			updateProgress();

			// Special handling for confirmation step
			if (window.currentStep === 5) {
				populateConfirmation();
			}
		}
	}
}

/**
 * Return to Previous Form Step
 *
 * Navigates back to the previous step in the multi-step donation process.
 * Maintains form state and allows users to modify previously entered data.
 *
 * @description Navigation Logic:
 * - Moves back one step if not on first step
 * - Preserves existing form data
 * - Updates progress indicator
 * - Re-displays previous step with saved data
 *
 * @example
 * // Called when user clicks "Back" button:
 * // Returns from step 3 to step 2
 * prevStep();
 */
function prevStep() {
	if (window.currentStep > 1) {
		window.currentStep--;
		showStep(window.currentStep);
		updateProgress();
	}
}

function showStep(stepNumber) {
	// Hide all form steps (use .form-step class, not just any element with data-step)
	document.querySelectorAll('.form-step').forEach((step) => {
		step.style.display = 'none';
		step.classList.remove('active');
	});

	// Show current step - handle both numbered steps and special steps like 'success'
	let currentStepElement;

	// Check for success step - handle both string and any truthy value
	if (stepNumber === 'success' || stepNumber === 6) {
		// Find success step by data-step attribute
		currentStepElement = document.querySelector('.form-step[data-step="success"]');
		if (!currentStepElement) {
			// Try as step 6 since it's the 6th form step
			currentStepElement = document.querySelector('.form-step[data-step="6"]');
		}
	} else {
		// Regular numbered step
		currentStepElement = document.querySelector(`.form-step[data-step="${stepNumber}"]`);
	}

	if (currentStepElement) {
		currentStepElement.style.display = 'block';
		currentStepElement.classList.add('active');
	} else {
		// As a fallback for success, just show a simple success message
		if (stepNumber === 'success') {
			const container = document.querySelector('.donation-form-container');
			if (container) {
				container.innerHTML = `
					<div style="text-align: center; padding: 50px;">
						<h2 style="color: #28a745;">Thank You!</h2>
						<p>Your donation has been submitted successfully.</p>
						<p>You will receive a confirmation email shortly.</p>
					</div>
				`;
			}
		}
	}

	// Update step indicators in the progress bar
	document.querySelectorAll('.step').forEach((step, index) => {
		step.classList.remove('active', 'completed');
		if (index + 1 < stepNumber) {
			step.classList.add('completed');
		} else if (index + 1 === stepNumber) {
			step.classList.add('active');
		}
	});
}

function updateProgress() {
	const progress = (window.currentStep / window.totalSteps) * 100;
	document.getElementById('form-progress').style.width = `${progress}%`;
}

function validateCurrentStep() {
	// Get the correct form step element (not the progress indicator)
	const formSteps = document.querySelectorAll('.form-step');
	const currentStepElement = formSteps[window.currentStep - 1]; // Convert 1-indexed to 0-indexed

	if (!currentStepElement) {
		return false;
	}

	const requiredFields = currentStepElement.querySelectorAll('[required]');
	let isValid = true;

	// Clear previous errors
	clearErrors();

	requiredFields.forEach((field) => {
		if (!field.value.trim()) {
			showFieldError(field, __('This field is required'));
			isValid = false;
		}
	});

	// Step-specific validation
	if (window.currentStep === 1) {
		const amount = parseFloat(document.getElementById('amount').value);
		if (!amount || amount <= 0) {
			showFieldError(document.getElementById('amount'), __('Amount must be greater than zero'));
			isValid = false;
		}
	}

	if (window.currentStep === 3) {
		const email = document.querySelector('[name="donor_email"]').value;
		if (!isValidEmail(email)) {
			showFieldError(document.querySelector('[name="donor_email"]'), __('Please enter a valid email address'));
			isValid = false;
		}
	}

	if (window.currentStep === 4) {
		const selectedPayment = document.querySelector('[name="payment_method"]:checked');
		if (!selectedPayment) {
			showAlert(__('Please select a payment method'), 'danger');
			isValid = false;
		} else if (selectedPayment.value === 'SEPA Direct Debit') {
			const consent = document.getElementById('sepa_consent');
			if (!consent || !consent.checked) {
				showAlert(__('Please read the mandate text and tick the consent box to continue.'), 'danger');
				isValid = false;
			}
		}
	}

	if (window.currentStep === 5) {
		const termsAccepted = document.getElementById('terms_accepted').checked;
		const privacyAccepted = document.getElementById('privacy_accepted').checked;

		if (!termsAccepted) {
			showAlert(__('Please accept the terms and conditions'), 'danger');
			isValid = false;
		}

		if (!privacyAccepted) {
			showAlert(__('Please accept the privacy policy'), 'danger');
			isValid = false;
		}
	}

	return isValid;
}

function collectStepData() {
	// Get the correct form step element (not the progress indicator)
	const formSteps = document.querySelectorAll('.form-step');
	const currentStepElement = formSteps[window.currentStep - 1]; // Convert 1-indexed to 0-indexed

	if (!currentStepElement) {
		return;
	}

	const inputs = currentStepElement.querySelectorAll('input, select, textarea');

	inputs.forEach((input) => {
		if (input.name) {
			// Only collect inputs that have a name attribute
			if (input.type === 'checkbox') {
				window.formData[input.name] = input.checked;
			} else if (input.type === 'radio') {
				if (input.checked) {
					window.formData[input.name] = input.value;
				}
			} else {
				window.formData[input.name] = input.value;
			}
		}
	});
}

function collectAllStepData() {
	// Collect data from all form steps, not just the current one
	const formSteps = document.querySelectorAll('.form-step');

	formSteps.forEach((step, index) => {
		const inputs = step.querySelectorAll('input, select, textarea');

		inputs.forEach((input) => {
			if (input.name) {
				// Only collect inputs that have a name attribute
				if (input.type === 'checkbox') {
					window.formData[input.name] = input.checked;
				} else if (input.type === 'radio') {
					if (input.checked) {
						window.formData[input.name] = input.value;
					}
				} else if (input.value) {
					// Only collect non-empty values
					window.formData[input.name] = input.value;
				}
			}
		});
	});
}

function setupFormValidation() {
	// Add real-time validation for amount
	const amountField = document.getElementById('amount');
	if (amountField) {
		amountField.addEventListener('input', function () {
			const value = parseFloat(this.value);
			if (value > 0) {
				clearFieldError(this);
			}
		});
	}

	// Add real-time validation for email
	const emailField = document.querySelector('[name="donor_email"]');
	if (emailField) {
		emailField.addEventListener('blur', function () {
			if (isValidEmail(this.value)) {
				clearFieldError(this);
			}
		});
	}
}

function initializePaymentMethods() {
	// Set up payment method selection handlers
	document.querySelectorAll('.payment-method').forEach((method) => {
		method.addEventListener('click', function () {
			selectPaymentMethod(this);
		});
	});
}

function selectPaymentMethod(element) {
	// Remove selection from all methods
	document.querySelectorAll('.payment-method').forEach((method) => {
		method.classList.remove('selected');
	});

	// Select clicked method
	element.classList.add('selected');

	// Set radio button value
	const radio = element.querySelector('input[type="radio"]');
	if (radio) {
		radio.checked = true;
	}

	// Show method-specific fields
	showPaymentDetails(radio.value);
}

function showPaymentDetails(method) {
	const detailsContainer = document.getElementById('payment-details');
	let content = '';

	switch (method) {
		case 'SEPA Direct Debit':
			content = `
                <div style="margin-top: 20px; padding: 15px; background-color: #f8f9fa; border-radius: 4px;">
                    <h5>${__('SEPA Direct Debit')}</h5>
                    <p>${__('You will need to provide your IBAN and authorize us to collect the donation amount.')}</p>
                    <div class="form-group">
                        <label for="donor_iban">${__('IBAN')}</label>
                        <input type="text" class="form-control" name="donor_iban" placeholder="NL00 BANK 0000 0000 00">
                    </div>
                    <div class="form-group">
                        <h6>${__('SEPA Direct Debit mandate')}</h6>
                        <p id="sepa-mandate-consent-text" style="white-space: pre-line;"></p>
                        <input type="hidden" name="sepa_consent_text_hash" id="sepa-consent-text-hash">
                    </div>
                    <div class="form-check">
                        <input type="checkbox" class="form-check-input" name="sepa_consent" id="sepa_consent">
                        <label class="form-check-label" for="sepa_consent">
                            ${__('I have read the mandate text above and I agree to it.')}
                        </label>
                    </div>
                </div>
            `;
			break;

		case 'Bank Transfer':
			content = `
                <div style="margin-top: 20px; padding: 15px; background-color: #f8f9fa; border-radius: 4px;">
                    <h5>${__('Bank Transfer')}</h5>
                    <p>${__('You will receive bank details after submitting this form.')}</p>
                    <p class="text-muted">${__('Please include the payment reference in your transfer description.')}</p>
                </div>
            `;
			break;

		case 'Mollie':
			content = `
                <div style="margin-top: 20px; padding: 15px; background-color: #f8f9fa; border-radius: 4px;">
                    <h5>${__('Online Payment')}</h5>
                    <p>${__('You will be redirected to our secure payment provider to complete your donation.')}</p>
                    <p class="text-muted">${__('Supports iDEAL, credit cards, and other payment methods.')}</p>
                </div>
            `;
			break;

		case 'Cash':
			content = `
                <div style="margin-top: 20px; padding: 15px; background-color: #f8f9fa; border-radius: 4px;">
                    <h5>${__('Cash Payment')}</h5>
                    <p>${__('You can pay in cash at our office or during events.')}</p>
                    <p class="text-muted">${__('We will provide you with contact information for payment arrangements.')}</p>
                </div>
            `;
			break;
	}

	detailsContainer.innerHTML = content;

	if (method === 'SEPA Direct Debit') {
		// Text and hash come from the server-rendered source (donate.html). The text goes in via
		// textContent, never innerHTML; the server refuses consent whose hash no longer matches.
		const source = document.getElementById('sepa-mandate-source');
		document.getElementById('sepa-mandate-consent-text').textContent = source.textContent.trim();
		document.getElementById('sepa-consent-text-hash').value = source.dataset.textHash;
	}
}

function populateConfirmation() {
	// Collect data from all form steps before showing confirmation
	collectAllStepData();

	// Generate summary with better error handling
	const amount = parseFloat(window.formData.amount || 0);
	const donationType = window.formData.donation_type || 'Not specified';
	const donationStatus = window.formData.donation_status || 'One-time';
	const donorName = window.formData.donor_name || 'Not provided';
	const donorEmail = window.formData.donor_email || 'Not provided';

	// Get payment method text
	let paymentMethodText = window.formData.payment_method || 'Not selected';
	const selectedPaymentElement = document.querySelector('[name="payment_method"]:checked');
	if (selectedPaymentElement) {
		const paymentMethodContainer = selectedPaymentElement.closest('.payment-method');
		if (paymentMethodContainer) {
			const labelElement = paymentMethodContainer.querySelector('h5');
			if (labelElement) {
				paymentMethodText = labelElement.textContent;
			}
		}
	}

	// Determine frequency display text
	let frequencyText = donationStatus;
	let nextPaymentText = '';

	if (donationStatus === 'Recurring') {
		const subscriptionInterval = window.formData.subscription_interval || '1 month';

		// Convert billing cycle to readable format
		frequencyText = getFrequencyDisplayText(subscriptionInterval);
		nextPaymentText = `${frequencyText} after initial payment`;
	} else {
		frequencyText = 'One-time';
	}

	let summaryHtml = `
        <div class="summary-row">
            <span>${__('Donation Amount')}:</span>
            <span><strong>€${amount.toFixed(2)}</strong></span>
        </div>
        <div class="summary-row">
            <span>${__('Frequency')}:</span>
            <span>${escapeText(frequencyText)}</span>
        </div>`;

	// Add next payment info for recurring donations only
	if (donationStatus === 'Recurring') {
		summaryHtml += `
        <div class="summary-row">
            <span>${__('Next Payment')}:</span>
            <span>${escapeText(nextPaymentText)}</span>
        </div>`;
	}

	summaryHtml += `
        <div class="summary-row">
            <span>${__('Purpose')}:</span>
            <span>${escapeText(getPurposeSummary())}</span>
        </div>
        <div class="summary-row">
            <span>${__('Donor')}:</span>
            <span>${escapeText(donorName)} (${escapeText(donorEmail)})</span>
        </div>
        <div class="summary-row">
            <span>${__('Payment Method')}:</span>
            <span>${escapeText(paymentMethodText)}</span>
        </div>
        <div class="summary-row">
            <span>${__('Total Amount')}:</span>
            <span><strong>€${amount.toFixed(2)}</strong></span>
        </div>
    `;

	document.getElementById('donation-summary').innerHTML = summaryHtml;
}

function getPurposeSummary() {
	const purposeType = window.formData.donation_purpose_type || 'General';

	switch (purposeType) {
		case 'Campaign':
			return `${__('Campaign')}: ${window.formData.campaign_reference || __('Not specified')}`;
		case 'Chapter':
			return `${__('Chapter')}: ${window.formData.chapter_reference || __('Not specified')}`;
		case 'Specific Goal':
			return `${__('Specific Goal')}: ${window.formData.specific_goal_description || __('Not specified')}`;
		default:
			return __('General Fund');
	}
}

function submitDonation() {
	if (!validateCurrentStep()) {
		return;
	}

	// Show loading state
	const submitBtn = document.getElementById('submit-btn');
	const submitText = document.getElementById('submit-text');
	const submitLoading = document.getElementById('submit-loading');

	submitBtn.disabled = true;
	submitText.style.display = 'none';
	submitLoading.style.display = 'inline-block';

	// Collect final form data from all steps
	collectAllStepData();

	// Submit to backend
	frappe.call({
		method: 'verenigingen.templates.pages.donate.submit_donation',
		args: window.formData,
		type: 'POST',
		callback(response) {
			submitBtn.disabled = false;
			submitText.style.display = 'inline-block';
			submitLoading.style.display = 'none';

			// Handle OperationResult format
			const data = unwrapOperationResult(response.message);
			if (data && data.success !== false) {
				showSuccessStep(data);
			} else {
				const errorMsg = verenigingen.utils.getErrorMessage(response.message, __('An error occurred'));
				showAlert(escapeText(errorMsg), 'danger');
			}
		},
		error(error) {
			submitBtn.disabled = false;
			submitText.style.display = 'inline-block';
			submitLoading.style.display = 'none';

			showAlert(__('An error occurred while submitting your donation. Please try again.'), 'danger');
		}
	});
}

function showSuccessStep(response) {
	// Show success step
	window.currentStep = 'success';
	showStep('success');

	// Update progress to 100%
	document.getElementById('form-progress').style.width = '100%';

	// Populate success details
	let successContent = `
        <div class="alert alert-success">
            <strong>${__('Donation ID')}:</strong> ${escapeText(response.donation_id)}<br>
            <strong>${__('Amount')}:</strong> €${parseFloat(window.formData.amount).toFixed(2)}
        </div>
    `;

	// Add payment-specific instructions
	if (response.payment_info) {
		if (response.payment_info.status === 'awaiting_transfer') {
			successContent += `
                <div class="bank-details">
                    <h5>${__('Bank Transfer Details')}</h5>
                    <p><strong>${__('Account Holder')}:</strong> ${escapeText(response.payment_info.bank_details.account_holder)}</p>
                    <p><strong>${__('IBAN')}:</strong> ${escapeText(response.payment_info.bank_details.iban)}
                       <button class="copy-button" data-copy="${escapeText(response.payment_info.bank_details.iban)}" onclick="copyToClipboard(this.dataset.copy)">${__('Copy')}</button></p>
                    <p><strong>${__('BIC')}:</strong> ${escapeText(response.payment_info.bank_details.bic)}</p>
                    <p><strong>${__('Reference')}:</strong> ${escapeText(response.payment_info.bank_details.reference)}
                       <button class="copy-button" data-copy="${escapeText(response.payment_info.bank_details.reference)}" onclick="copyToClipboard(this.dataset.copy)">${__('Copy')}</button></p>
                    <p><strong>${__('Amount')}:</strong> €${escapeText(response.payment_info.bank_details.amount)}</p>
                </div>
                <p class="text-info">${escapeText(response.payment_info.instructions)}</p>
            `;
		} else if (
			response.payment_info.status === 'subscription_redirect_required' &&
			response.payment_info.payment_url
		) {
			// Handle Mollie subscription redirect
			successContent += `
                <div class="alert alert-success">
                    <h5>${__('Setting Up Your Recurring Donation')}</h5>
                    <p>${escapeText(response.payment_info.message)}</p>
                    <p><small>${escapeText(response.payment_info.info)}</small></p>
                    <div style="margin-top: 10px;">
                        <strong>Details:</strong><br>
                        • Subscription ID: ${escapeText(response.payment_info.subscription_id)}<br>
                        • Amount: €${escapeText(window.formData.amount)}<br>
                        • Frequency: ${escapeText(getFrequencyDisplayText(window.formData.subscription_interval || '1 month'))}<br>
                    </div>
                </div>
                <p class="text-primary">${__('You will be redirected to complete the initial payment in 3 seconds...')}</p>
            `;

			// Auto-redirect to subscription payment page
			setTimeout(() => {
				window.open(response.payment_info.payment_url, '_self');
			}, 3000);
		} else if (response.payment_info.status === 'redirect_required' && response.payment_info.payment_url) {
			// Handle regular Mollie payment redirect
			successContent += `
                <div class="alert alert-info">
                    <h5>${__('Redirecting to Payment Provider')}</h5>
                    <p>${escapeText(response.payment_info.message)}</p>
                    <p>${escapeText(response.payment_info.info)}</p>
                    <div style="margin-top: 15px;">
                        <button type="button" class="btn btn-primary" data-url="${escapeText(response.payment_info.payment_url)}" onclick="window.open(this.dataset.url, '_self')">
                            ${__('Complete Payment')} →
                        </button>
                    </div>
                    ${response.payment_info.expires_at ? `<p class="text-muted"><small>${__('Payment link expires')}: ${new Date(response.payment_info.expires_at).toLocaleString()}</small></p>` : ''}
                </div>
            `;

			// Auto-redirect after a short delay
			setTimeout(() => {
				window.open(response.payment_info.payment_url, '_self');
			}, 3000);
		} else {
			successContent += `
                <div class="alert alert-info">
                    ${escapeText(response.payment_info.message || '')}
                    ${response.payment_info.info ? `<br><small>${escapeText(response.payment_info.info)}</small>` : ''}
                </div>
            `;
		}
	}

	successContent += `
        <p>${__('You will receive a confirmation email shortly with all the details.')}</p>
    `;

	document.getElementById('success-details').innerHTML = successContent;
}

// Utility functions
function setAmount(amount) {
	document.getElementById('amount').value = amount;
	clearFieldError(document.getElementById('amount'));
}

function selectGiveFrequency(frequency, button) {
	// Update button states
	document.querySelectorAll('.give-frequency-btn').forEach((btn) => {
		btn.classList.remove('active', 'btn-primary');
		btn.classList.add('btn-secondary');
	});
	button.classList.remove('btn-secondary');
	button.classList.add('btn-primary', 'active');

	// Update hidden field
	const donationStatusField = document.getElementById('donation_status');
	if (frequency === 'once') {
		donationStatusField.value = 'One-time';
		document.getElementById('recurring-frequency-options').style.display = 'none';
		document.getElementById('recurring-benefits').style.display = 'none';
	} else {
		donationStatusField.value = 'Recurring';
		document.getElementById('recurring-frequency-options').style.display = 'block';
		document.getElementById('recurring-benefits').style.display = 'block';
		// Auto-select first frequency option if none selected
		const selectedFrequency = document.querySelector('.frequency-option-btn.active');
		if (!selectedFrequency) {
			const firstFrequencyBtn = document.querySelector('.frequency-option-btn');
			if (firstFrequencyBtn) {
				selectFrequencyOption(firstFrequencyBtn.getAttribute('data-interval'), firstFrequencyBtn);
			}
		}
	}
}

function selectFrequencyOption(interval, button) {
	// Update button states
	document.querySelectorAll('.frequency-option-btn').forEach((btn) => {
		btn.classList.remove('active', 'btn-primary');
		btn.classList.add('btn-secondary');
	});
	button.classList.remove('btn-secondary');
	button.classList.add('btn-primary', 'active');

	// Update hidden field
	document.getElementById('subscription_interval').value = interval;
}

function togglePurposeFields() {
	const purposeType = document.getElementById('donation_purpose_type').value;

	// Hide all purpose-specific fields
	document.getElementById('campaign-field').style.display = 'none';
	document.getElementById('chapter-field').style.display = 'none';
	document.getElementById('goal-field').style.display = 'none';

	// Show relevant field
	switch (purposeType) {
		case 'Campaign':
			document.getElementById('campaign-field').style.display = 'block';
			break;
		case 'Chapter':
			document.getElementById('chapter-field').style.display = 'block';
			break;
		case 'Specific Goal':
			document.getElementById('goal-field').style.display = 'block';
			break;
	}
}

// Note: toggleRecurringOptions has been replaced by selectGiveFrequency
// Keeping a stub for backwards compatibility if called from elsewhere
function toggleRecurringOptions() {
	const donationStatus = document.getElementById('donation_status').value;
	if (donationStatus === 'Recurring') {
		document.getElementById('recurring-frequency-options').style.display = 'block';
		document.getElementById('recurring-benefits').style.display = 'block';
	} else {
		document.getElementById('recurring-frequency-options').style.display = 'none';
		document.getElementById('recurring-benefits').style.display = 'none';
	}
}

function toggleAnbiFields() {
	const checkbox = document.getElementById('request_anbi');
	const fields = document.getElementById('anbi-fields');

	if (checkbox.checked) {
		fields.style.display = 'block';
		// Auto-generate ANBI agreement number if empty
		const numberField = document.querySelector('[name="anbi_agreement_number"]');
		if (!numberField.value) {
			frappe.call({
				method: 'verenigingen.verenigingen.doctype.donation.donation.generate_anbi_agreement_number',
				callback(response) {
					if (response.message) {
						numberField.value = response.message;
					}
				}
			});
		}
	} else {
		fields.style.display = 'none';
	}
}

function isValidEmail(email) {
	const emailRegex = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
	return emailRegex.test(email);
}

function showAlert(message, type = 'info') {
	const alertContainer = document.getElementById('alert-container');
	const alert = document.createElement('div');
	alert.className = `alert alert-${type}`;
	alert.innerHTML = `
        ${message}
        <button type="button" style="float: right; background: none; border: none; font-size: 18px; line-height: 1; opacity: 0.7;" onclick="this.parentElement.remove()">×</button>
    `;

	alertContainer.innerHTML = '';
	alertContainer.appendChild(alert);

	// Auto-remove after 5 seconds
	setTimeout(() => {
		if (alert.parentElement) {
			alert.remove();
		}
	}, 5000);
}

function showFieldError(field, message) {
	// Remove existing error
	clearFieldError(field);

	// Add error styling
	field.style.borderColor = '#dc3545';

	// Add error message
	const errorDiv = document.createElement('div');
	errorDiv.className = 'field-error';
	errorDiv.style.color = '#dc3545';
	errorDiv.style.fontSize = '12px';
	errorDiv.style.marginTop = '4px';
	errorDiv.textContent = message;

	field.parentElement.appendChild(errorDiv);
}

function clearFieldError(field) {
	field.style.borderColor = '';
	const errorDiv = field.parentElement.querySelector('.field-error');
	if (errorDiv) {
		errorDiv.remove();
	}
}

function clearErrors() {
	document.querySelectorAll('.field-error').forEach((error) => error.remove());
	document.querySelectorAll('.form-control').forEach((field) => {
		field.style.borderColor = '';
	});
}

function copyToClipboard(text) {
	navigator.clipboard.writeText(text).then(() => {
		showAlert(__('Copied to clipboard!'), 'success');
	});
}

// Initialize the donation form when DOM is ready
function initializeDonationForm() {
	// Initialize global variables
	window.currentStep = 1;
	window.formData = {};

	// Show step 1
	showStep(1);

	// Set up form validation
	setupFormValidation();

	// Initialize payment methods
	initializePaymentMethods();
}

// Initialize on DOM content loaded
document.addEventListener('DOMContentLoaded', () => {
	initializeDonationForm();
});

// Also initialize if DOM is already loaded (for dynamic loading)
if (document.readyState === 'loading') {
	document.addEventListener('DOMContentLoaded', initializeDonationForm);
} else {
	initializeDonationForm();
}

// Expose functions globally for inline event handlers
window.nextStep = nextStep;
window.prevStep = prevStep;
window.setAmount = setAmount;
window.selectGiveFrequency = selectGiveFrequency;
window.selectFrequencyOption = selectFrequencyOption;
window.selectPaymentMethod = selectPaymentMethod;
window.togglePurposeFields = togglePurposeFields;
window.toggleAnbiFields = toggleAnbiFields;
window.submitDonation = submitDonation;
window.copyToClipboard = copyToClipboard;
window.initializeDonationForm = initializeDonationForm;
