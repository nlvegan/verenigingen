/**
 * OperationResult Helper Utilities
 *
 * Centralized utilities for handling OperationResult API responses.
 * OperationResult.to_dict() (the real, empirically-verified wire shape -- see
 * #674) is nested: {success, data, meta} on success, {success, error: {message,
 * errors, code, http_status}, meta} on failure. There is NO top-level "data" on
 * failure and no top-level "message" at all -- the failure text lives at
 * `error.message`. A legacy flat schema (`to_dict(nested=False)`) instead puts
 * a plain string directly under "error".
 *
 * These helpers provide:
 * - XSS-safe HTML escaping
 * - Consistent response unwrapping
 * - Error message extraction
 * - Success message extraction
 *
 * Usage: Available globally via verenigingen.utils namespace
 */

// Ensure namespace exists
frappe.provide('verenigingen.utils');

/**
 * Escape HTML to prevent XSS attacks
 * @param {*} str - Value to escape (handles null/undefined)
 * @returns {string} HTML-escaped string
 */
verenigingen.utils.escapeHtml = function (str) {
	if (str == null) {
		return '';
	}
	// Escape quotes too, so output is safe in attribute contexts (e.g. value="...").
	return String(str)
		.replace(/&/g, '&amp;')
		.replace(/</g, '&lt;')
		.replace(/>/g, '&gt;')
		.replace(/"/g, '&quot;')
		.replace(/'/g, '&#39;');
};

/**
 * Escape stored member text for HTML exactly once.
 *
 * Stored text is either raw (application and desk writes) or already entity-encoded (self-service
 * writes pass through html.escape). Decode exactly the entities Python's html.escape and
 * frappe.utils.escape_html (Python and JS) emit, in one pass, then escape. Text that only looks like
 * an entity (&copy; &nbsp; &lt without a semicolon) is left as typed. Keep the set in step with
 * verenigingen.utils.email_subject.decode_escaped_entities.
 * @param {*} value - Stored text (handles null/undefined)
 * @returns {string} HTML-escaped string
 */
verenigingen.utils.escapeTextOnce = function (value) {
	const decoded_chars = {
		'&amp;': '&',
		'&lt;': '<',
		'&gt;': '>',
		'&quot;': '"',
		'&apos;': "'",
		'&#39;': "'",
		'&#x27;': "'",
		'&#x60;': '`',
		'&#x3d;': '='
	};
	const decoded = String(value == null ? '' : value).replace(
		/&(?:amp|lt|gt|quot|apos|#39|#x27|#x60|#x3d);/gi,
		(entity) => decoded_chars[entity.toLowerCase()]
	);
	return frappe.utils.escape_html(decoded);
};

/**
 * Show a Text Editor value as inert plain text: block ends and <br> become line breaks, the markup is
 * parsed in a detached document (nothing loads or runs) and only its text is kept, then escaped.
 * Render the result in an element with white-space: pre-wrap.
 * @param {*} html - Text Editor value
 * @returns {string} HTML-escaped text
 */
verenigingen.utils.editorTextAsEscapedText = function (html) {
	const with_breaks = String(html == null ? '' : html).replace(/<\/(p|div)>|<br\s*\/?>/gi, '$&\n');
	return frappe.utils.escape_html(frappe.utils.html2text(with_breaks).trim());
};

/**
 * Unwrap OperationResult format responses to get the data payload
 * @param {*} message - Response from frappe.call (r.message)
 * @returns {*} The data payload if success, null if failed, or original value if not OperationResult
 */
verenigingen.utils.unwrapOperationResult = function (message) {
	if (message && typeof message === 'object' && 'success' in message) {
		// OperationResult.to_dict()'s nested schema (the default) puts a failure's
		// details under "error", not "data" -- there is no top-level "data" key at
		// all on failure. Checking 'data' in message here used to make every
		// failure fall through to `return message` below (the whole envelope,
		// which is truthy), so callers doing `if (unwrapOperationResult(...))`
		// read every failure as a success (#674).
		if (!message.success) {
			return null;
		}
		if ('data' in message) {
			return message.data;
		}
	}
	return message;
};

/**
 * Get error message from OperationResult or plain response
 * Handles multiple error formats: error (nested object or string), error_message,
 * errors[], message
 * @param {*} message - Response from frappe.call (r.message)
 * @param {string} defaultMsg - Default message if none found
 * @returns {string} Error message
 */
verenigingen.utils.getErrorMessage = function (message, defaultMsg) {
	if (message && typeof message === 'object') {
		if ('success' in message && !message.success) {
			// OperationResult.to_dict()'s nested schema puts the failure text
			// under "error" as an object {message, errors, code, http_status}
			// (#674). Checked first because it is the one shape a real
			// OperationResult failure actually produces, but only inside the
			// success===false guard: a success-flagged response that happens to
			// carry an unrelated `error` field (e.g. a validation sub-result)
			// must not have that field mined for the top-level message.
			if (message.error && typeof message.error === 'object') {
				if (message.error.message) {
					return message.error.message;
				}
				if (Array.isArray(message.error.errors) && message.error.errors.length > 0) {
					return message.error.errors.join('; ');
				}
			}
			// Check for error_message (common in OperationResult)
			if (message.error_message) {
				return message.error_message;
			}
			// Check for errors array (common in validation results)
			if (message.errors && Array.isArray(message.errors) && message.errors.length > 0) {
				return message.errors.join('; ');
			}
			// Fall back to the generic message field, then to a string `error`
			// (the legacy flat schema, to_dict(nested=False)) -- `error` is
			// ambiguous between a human message and a machine code, so it is
			// the last resort, after the fields more likely to hold prose.
			return message.message || (typeof message.error === 'string' ? message.error : defaultMsg);
		}
		// Check individual fields even without success flag
		if (message.error_message) {
			return message.error_message;
		}
		if (message.errors && Array.isArray(message.errors) && message.errors.length > 0) {
			return message.errors.join('; ');
		}
		if (message.message) {
			return message.message;
		}
	}
	return String(message || defaultMsg);
};

/**
 * Get the success message from an OperationResult (#1490).
 *
 * On the nested schema (to_dict() default) the `message=` kwarg of
 * `OperationResult.ok(data, message=...)` lands in metadata, so the success text is
 * `meta.message` -- never a top-level "message". The legacy flat schema
 * (`to_dict(nested=False)`) flattens metadata to the top level instead; that shape is
 * deliberately NOT read here (the inlined `meta.message` reads this replaces never read
 * it either), so it yields the default.
 * @param {*} message - Response from frappe.call (r.message)
 * @param {string} defaultMsg - Text when the response carries no success message
 * @returns {string} meta.message, or defaultMsg
 */
verenigingen.utils.getSuccessMessage = function (message, defaultMsg) {
	if (message && typeof message === 'object' && message.meta && typeof message.meta === 'object') {
		return message.meta.message || defaultMsg;
	}
	return defaultMsg;
};

/**
 * Readable text for a refused/failed Frappe HTTP call, from the parsed JSON ERROR BODY (#2231).
 *
 * Never returns `body.exc`: on a 4xx/5xx that is the raw Python traceback as a JSON string.
 * Prefers `_server_messages` (what `frappe.throw` showed the user), then the `exception` line with its
 * "dotted.module.Class: " prefix removed. A PermissionError about a missing member record is replaced
 * by the fixed "not linked to a membership" sentence (the one #1936's strict gate raises).
 * @param {Object} body - parsed response body (xhr.responseJSON / await response.json())
 * @param {string} fallback - text when the body carries nothing readable
 * @returns {string}
 */
verenigingen.utils.getHttpErrorMessage = function (body, fallback) {
	// Plain text via the browser's own HTML parser (it never runs scripts); a regex cannot do this
	// (CodeQL js/incomplete-multi-character-sanitization). Parsing decodes entities, so a message such
	// as "&lt;script&gt;" comes out as "<script>"; repeat until stable so that cannot survive as
	// markup, and give up (empty) rather than return something still changing after a few passes.
	const stripTags = (text) => {
		let current = String(text);
		for (let pass = 0; pass < 5; pass++) {
			const next = new DOMParser().parseFromString(current, 'text/html').body.textContent;
			if (next === current) {
				return next.trim();
			}
			current = next;
		}
		return '';
	};
	const notLinked = () =>
		__('Your account is not linked to a membership. Please contact the office to have it linked.');
	if (!body || typeof body !== 'object') {
		return fallback;
	}
	const exception = typeof body.exception === 'string' ? body.exception : '';
	if (body.exc_type === 'PermissionError' && /No member record found/i.test(exception)) {
		return notLinked();
	}
	if (typeof body._server_messages === 'string') {
		try {
			const texts = JSON.parse(body._server_messages)
				.map((raw) => {
					try {
						return JSON.parse(raw).message;
					} catch (e) {
						return raw;
					}
				})
				.map(stripTags)
				.filter(Boolean);
			if (texts.length) {
				return texts.join(' ');
			}
		} catch (e) {
			// fall through to the exception line
		}
	}
	const line = stripTags(exception.split('\n')[0].replace(/^[\w.]+(Error|Exception):\s*/, ''));
	if (line) {
		return line;
	}
	return typeof body.message === 'string' && body.message ? stripTags(body.message) : fallback;
};

/**
 * Check if response is a successful OperationResult
 * @param {*} message - Response from frappe.call (r.message)
 * @returns {boolean} True if successful OperationResult
 */
verenigingen.utils.isSuccessResult = function (message) {
	return message && typeof message === 'object' && message.success === true;
};

/**
 * Check if response is a failed OperationResult
 * @param {*} message - Response from frappe.call (r.message)
 * @returns {boolean} True if failed OperationResult
 */
verenigingen.utils.isFailureResult = function (message) {
	return message && typeof message === 'object' && message.success === false;
};

/**
 * Handle OperationResult response with success/failure callbacks
 * @param {*} message - Response from frappe.call (r.message)
 * @param {Object} options - Handler options
 * @param {Function} options.onSuccess - Called with data on success
 * @param {Function} options.onFailure - Called with error message on failure
 * @param {Function} options.onLegacy - Called for non-OperationResult responses
 */
verenigingen.utils.handleOperationResult = function (message, options) {
	options = options || {};

	if (message && typeof message === 'object' && 'success' in message) {
		// OperationResult format
		if (message.success) {
			if (options.onSuccess) {
				options.onSuccess(message.data, message);
			}
		} else {
			if (options.onFailure) {
				options.onFailure(message.message || 'Operation failed', message);
			}
		}
	} else {
		// Legacy format - pass through
		if (options.onLegacy) {
			options.onLegacy(message);
		} else if (options.onSuccess) {
			// Treat legacy responses as success by default
			options.onSuccess(message);
		}
	}
};

/**
 * Format the "Loaded N invoices" alert for the SEPA batch loader dialog (#1219).
 *
 * `load_unpaid_invoices` / `load_unpaid_invoices_secure` report the true eligible
 * count as a sibling response key (`r.total_eligible`, NOT folded into `r.message`
 * -- see the endpoints' docstrings), so a truncated load can be told apart from a
 * complete one. `totalEligible` is only ever compared, never trusted blindly: a
 * missing/non-numeric value (legacy caller, older cached JS) or one that is not
 * actually greater than what was loaded falls back to the plain message.
 *
 * @param {number} loadedCount - invoices actually returned (data.length)
 * @param {*} totalEligible - r.total_eligible from the response, or undefined
 * @returns {{message: string, indicator: string}}
 */
verenigingen.utils.formatLoadedInvoicesAlert = function (loadedCount, totalEligible) {
	const truncated = typeof totalEligible === 'number' && totalEligible > loadedCount;
	if (!truncated) {
		return { message: __('Loaded {0} invoices', [loadedCount]), indicator: 'green' };
	}
	return {
		message: __('Loaded {0} of {1} eligible invoices — raise "Maximum Invoices" to load the rest', [
			loadedCount,
			totalEligible
		]),
		indicator: 'orange'
	};
};

/**
 * Parse `check_donor_exists`'s OperationResult envelope into a UI-ready shape (#1400).
 *
 * `general_api.check_donor_exists` returns `DonorManagementService.check_donor_exists`'s
 * `OperationResult`, and the whitelisted endpoint's `@standard_api` decorator serializes
 * it via `to_dict(scrub_sensitive=True)` -- the NESTED schema (default `nested=True`),
 * not the flat one. So `donor_name`/`donor_display_name` live under `data`, and
 * `exists`/`ambiguous` live under `meta` -- never at the top level. Reading
 * `message.exists`/`message.donor_name` directly (the previous member.js code) always
 * read `undefined`, so the "existing donor" branch never fired.
 *
 * Also handles the ambiguous-match shape (more than one Donor record matches, see
 * #1389): `meta.ambiguous === true` with `data.donor_name` set to `null`. That must
 * never be treated as "exists" -- routing to a Donor form with a null/undefined name
 * would either error or open the wrong record.
 *
 * @param {*} message - r.message from frappe.call to check_donor_exists
 * @returns {{status: 'exists'|'ambiguous'|'none', donorName: string|null}}
 *   status is 'none' for a failed OperationResult or any unrecognised shape --
 *   fails closed to the "Create Donor Record" branch rather than the "View" one.
 */
verenigingen.utils.parseDonorExistsResponse = function (message) {
	if (!message || typeof message !== 'object' || message.success !== true) {
		return { status: 'none', donorName: null };
	}
	const meta = message.meta && typeof message.meta === 'object' ? message.meta : {};
	const data = message.data && typeof message.data === 'object' ? message.data : {};

	if (meta.ambiguous === true) {
		return { status: 'ambiguous', donorName: null };
	}
	if (meta.exists === true && data.donor_name) {
		return { status: 'exists', donorName: data.donor_name };
	}
	return { status: 'none', donorName: null };
};

/**
 * Render one value as a quoted CSV cell that spreadsheets cannot execute.
 * Embedded quotes are doubled (RFC 4180); a value starting with = + - @ tab or CR
 * gets a leading apostrophe so Excel/LibreOffice read it as text, not a formula.
 * Use for every user-influenced value in a client-side CSV export.
 * @param {*} value - Cell value (null/undefined become empty)
 * @returns {string} The cell including its surrounding double quotes
 */
verenigingen.utils.csvCell = function (value) {
	let text = value == null ? '' : String(value);
	if (/^[=+\-@\t\r]/.test(text)) {
		text = `'${text}`;
	}
	return `"${text.replace(/"/g, '""')}"`;
};

/**
 * "YYYY-MM-DD" of a Date's LOCAL calendar day, optionally `offsetDays` calendar days away.
 *
 * Date inputs and Frappe date fields carry the user's local day. `date.toISOString()
 * .split('T')[0]` is the UTC day instead, which is yesterday or tomorrow for an hour or more
 * every day on any non-UTC browser (00:00-01:00 in Amsterdam; the evening in New York) (#4292).
 * Not in the operation-result family, but this is the util file every portal page already loads.
 * @param {Date} [date] - Defaults to now. Not modified.
 * @param {number} [offsetDays] - Calendar days to add (negative = past), DST-safe.
 * @returns {string} Local date as YYYY-MM-DD
 */
verenigingen.utils.localDateString = function (date, offsetDays) {
	const d = new Date(date === undefined ? Date.now() : date.getTime());
	if (offsetDays) {
		d.setDate(d.getDate() + offsetDays);
	}
	const pad = (n) => String(n).padStart(2, '0');
	return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
};

/**
 * Local midnight of a 'YYYY-MM-DD' calendar day (#4513).
 *
 * `new Date('YYYY-MM-DD')` is UTC midnight, i.e. the PREVIOUS local day anywhere west of UTC, so
 * a date input or a Frappe/Mollie date read that way shows, counts and compares one day early.
 * The date is built from its parts instead. Returns null for anything that is not exactly a real
 * 'YYYY-MM-DD' day (a rolled-over '2026-02-30', a datetime, a Date object), so a caller decides
 * what a missing or malformed value means.
 * @param {string} ymd - Calendar day as 'YYYY-MM-DD'
 * @returns {Date|null} A new Date at local 00:00 of that day, or null
 */
verenigingen.utils.parseLocalDate = function (ymd) {
	const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(typeof ymd === 'string' ? ymd : '');
	if (!match) {
		return null;
	}
	const [year, month, day] = [Number(match[1]), Number(match[2]), Number(match[3])];
	const date = new Date(year, month - 1, day);
	if (date.getFullYear() !== year || date.getMonth() !== month - 1 || date.getDate() !== day) {
		return null;
	}
	return date;
};

/**
 * Completed calendar years between a 'YYYY-MM-DD' birth date and today, on the BROWSER's
 * local day (#4507). The server counts completed years on the site's day
 * (AgeValidator.calculate_age -> getdate(today())); the local day is the closest match the
 * client has.
 *
 * The birth date is read as a local day (parseLocalDate). Returns null for anything that is not
 * a real date (a rolled-over '2026-02-30' included), so a caller can leave the value to the server.
 * @param {string} ymd - Birth date as 'YYYY-MM-DD'
 * @param {Date} [now] - Reference instant (defaults to the current time)
 * @returns {number|null} Completed years, or null when ymd is not a valid date
 */
verenigingen.utils.completedAgeYears = function (ymd, now) {
	const born = verenigingen.utils.parseLocalDate(ymd);
	if (!born) {
		return null;
	}
	const today = now || new Date();
	let age = today.getFullYear() - born.getFullYear();
	if (
		today.getMonth() < born.getMonth() ||
		(today.getMonth() === born.getMonth() && today.getDate() < born.getDate())
	) {
		age -= 1;
	}
	return age;
};

// Also expose as global functions for backward compatibility with HTML templates
// that may have inline scripts without access to frappe namespace at load time
if (typeof window !== 'undefined') {
	window.escapeHtml = verenigingen.utils.escapeHtml;
	window.unwrapOperationResult = verenigingen.utils.unwrapOperationResult;
	window.getErrorMessage = verenigingen.utils.getErrorMessage;
	window.getSuccessMessage = verenigingen.utils.getSuccessMessage;
	window.getHttpErrorMessage = verenigingen.utils.getHttpErrorMessage;
	window.parseDonorExistsResponse = verenigingen.utils.parseDonorExistsResponse;
	window.completedAgeYears = verenigingen.utils.completedAgeYears;
}
