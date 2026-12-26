/**
 * @fileoverview Unit tests for the OperationResult helper utilities.
 *
 * Exercises the REAL module (verenigingen/public/js/utils/operation-result-helpers.js)
 * by requiring it directly so the coverage instrumenter measures it. The only
 * things stubbed are framework globals (frappe.provide / window) — the actual
 * unwrapping, error-extraction and XSS-escaping logic is the system under test.
 *
 * Business context: these helpers normalise the two backend response shapes the
 * app emits (OperationResult envelopes {success,data,message} vs legacy plain
 * payloads) and provide XSS-safe HTML escaping for member-facing UI. A regression
 * here silently corrupts every migrated API consumer.
 */

// --- Framework boundary setup (must run before requiring the module, which has
// load-time side effects: frappe.provide('verenigingen.utils')) ---
global.frappe = global.frappe || {};
global.frappe.provide = function provide(path) {
	const parts = path.split('.');
	let obj = global;
	for (const part of parts) {
		obj[part] = obj[part] || {};
		obj = obj[part];
	}
	return obj;
};

// Minimal translate stub: real `__(text, args)` substitutes {0}/{1}/... from
// args into text. The mock in tests/setup/frappe-mocks.js ignores args
// entirely (`(text) => text`), which would hide a wrong placeholder/arg-order
// bug in formatLoadedInvoicesAlert, so this one actually substitutes.
global.__ = function (text, args) {
	if (!args) {
		return text;
	}
	return text.replace(/\{(\d+)\}/g, (match, index) => {
		const value = args[Number(index)];
		return value === undefined ? match : String(value);
	});
};

require('../../public/js/utils/operation-result-helpers.js');
const utils = global.verenigingen.utils;

describe('OperationResult helpers', () => {
	describe('escapeHtml', () => {
		test('escapes angle brackets and ampersands to defeat XSS', () => {
			const escaped = utils.escapeHtml('<script>alert("x")&</script>');
			expect(escaped).not.toContain('<script>');
			expect(escaped).toContain('&lt;script&gt;');
			expect(escaped).toContain('&amp;');
		});

		test('returns empty string for null and undefined (no crash)', () => {
			expect(utils.escapeHtml(null)).toBe('');
			expect(utils.escapeHtml(undefined)).toBe('');
		});

		test('coerces non-string values to their string form', () => {
			expect(utils.escapeHtml(42)).toBe('42');
			expect(utils.escapeHtml(0)).toBe('0');
			expect(utils.escapeHtml(false)).toBe('false');
		});

		test('leaves plain text untouched', () => {
			expect(utils.escapeHtml('Jan de Vries')).toBe('Jan de Vries');
		});
	});

	describe('unwrapOperationResult', () => {
		test('returns the data payload for a successful envelope', () => {
			const envelope = { success: true, data: { member: 'M-001' }, message: 'ok' };
			expect(utils.unwrapOperationResult(envelope)).toEqual({ member: 'M-001' });
		});

		test('returns null for a failed envelope', () => {
			const envelope = { success: false, data: { member: 'M-001' }, message: 'nope' };
			expect(utils.unwrapOperationResult(envelope)).toBeNull();
		});

		test('passes legacy (non-envelope) responses through unchanged', () => {
			expect(utils.unwrapOperationResult({ foo: 'bar' })).toEqual({ foo: 'bar' });
			expect(utils.unwrapOperationResult('plain string')).toBe('plain string');
			expect(utils.unwrapOperationResult(null)).toBeNull();
		});

		test('treats an object missing the data key as legacy', () => {
			// success present but no data key -> not a full OperationResult
			expect(utils.unwrapOperationResult({ success: true })).toEqual({ success: true });
		});

		test('returns null for a REAL OperationResult.to_dict() nested-schema failure (#674)', () => {
			// This is the actual on-the-wire shape of OperationResult.to_dict() (the
			// default, nested=True) for a failure -- verified empirically via
			// `bench execute verenigingen.api.volunteer_application.submit_volunteer_application`:
			// there is no top-level "data" key on failure, only "error". The previous
			// `'data' in message` check made this fall through to `return message`
			// (the whole envelope, which is truthy), so every failure was read as a
			// success by callers doing `if (unwrapOperationResult(...))`.
			const nestedFailure = {
				success: false,
				timestamp: '2026-09-03 04:01:57.295664',
				error: {
					message: 'Missing required fields: first_name, last_name, email, birth_date, motivation',
					code: 'MISSING_REQUIRED_FIELDS'
				}
			};
			expect(utils.unwrapOperationResult(nestedFailure)).toBeNull();
		});
	});

	describe('getSuccessMessage (#1490)', () => {
		test('reads the success text from the nested schema meta.message', () => {
			const msg = { success: true, data: 'u@example.com', meta: { message: 'User account created' } };
			expect(utils.getSuccessMessage(msg, 'default')).toBe('User account created');
		});

		test('does not return the data payload or the default when meta.message is present', () => {
			const msg = { success: true, data: { message: 'from data' }, meta: { message: 'from meta' } };
			expect(utils.getSuccessMessage(msg, 'default')).toBe('from meta');
		});

		test('falls back to the default when meta.message is missing or empty', () => {
			expect(utils.getSuccessMessage({ success: true, data: 1 }, 'default')).toBe('default');
			expect(utils.getSuccessMessage({ success: true, meta: {} }, 'default')).toBe('default');
			expect(utils.getSuccessMessage({ success: true, meta: { message: '' } }, 'default')).toBe('default');
			expect(utils.getSuccessMessage({ success: true, meta: { action: 'created' } }, 'default')).toBe('default');
		});

		test('ignores the flat legacy schema (top-level message), as the inlined reads did', () => {
			expect(utils.getSuccessMessage({ success: true, data: 1, message: 'flat' }, 'default')).toBe('default');
			expect(
				utils.getSuccessMessage({ success: true, data: 1, message: 'flat', meta: { action: 'x' } }, 'default')
			).toBe('default');
			expect(utils.getSuccessMessage({ success: true, data: { message: 'from data' } }, 'default')).toBe(
				'default'
			);
		});

		test('returns the default for null, undefined, strings and a non-object meta', () => {
			expect(utils.getSuccessMessage(null, 'default')).toBe('default');
			expect(utils.getSuccessMessage(undefined, 'default')).toBe('default');
			expect(utils.getSuccessMessage('plain text', 'default')).toBe('default');
			expect(utils.getSuccessMessage({ success: true, meta: 'text' }, 'default')).toBe('default');
			expect(utils.getSuccessMessage({ success: true, meta: null }, 'default')).toBe('default');
		});

		test('does not read the failure text: a failed envelope with no meta.message gets the default', () => {
			const failure = { success: false, error: { message: 'boom' }, meta: { user: 'x' } };
			expect(utils.getSuccessMessage(failure, 'default')).toBe('default');
		});

		test('is exposed as a window global for non-module callers', () => {
			expect(typeof window.getSuccessMessage).toBe('function');
			expect(window.getSuccessMessage).toBe(utils.getSuccessMessage);
		});
	});

	describe('getErrorMessage', () => {
		test('prefers error_message on a failed envelope', () => {
			const msg = { success: false, error_message: 'IBAN invalid', message: 'generic' };
			expect(utils.getErrorMessage(msg, 'default')).toBe('IBAN invalid');
		});

		test('joins an errors[] array when no error_message', () => {
			const msg = { success: false, errors: ['Email required', 'Name required'] };
			expect(utils.getErrorMessage(msg, 'default')).toBe('Email required; Name required');
		});

		test('falls back to message field, then to the default', () => {
			expect(utils.getErrorMessage({ success: false, message: 'boom' }, 'd')).toBe('boom');
			expect(utils.getErrorMessage({ success: false }, 'fallback')).toBe('fallback');
		});

		test('extracts fields even without a success flag', () => {
			expect(utils.getErrorMessage({ error_message: 'x' }, 'd')).toBe('x');
			expect(utils.getErrorMessage({ errors: ['a', 'b'] }, 'd')).toBe('a; b');
			expect(utils.getErrorMessage({ message: 'm' }, 'd')).toBe('m');
		});

		test('stringifies non-object input or uses default', () => {
			expect(utils.getErrorMessage('literal', 'd')).toBe('literal');
			expect(utils.getErrorMessage(null, 'default msg')).toBe('default msg');
		});

		test('ignores an empty errors array', () => {
			const msg = { success: false, errors: [], message: 'fallback message' };
			expect(utils.getErrorMessage(msg, 'd')).toBe('fallback message');
		});

		test('extracts the message from a REAL OperationResult.to_dict() nested-schema failure (#674)', () => {
			// Same real shape as the unwrapOperationResult test above. Neither
			// `error_message`, `errors` (top-level), nor `message` exist on this
			// envelope -- the text lives at `error.message` -- so the previous
			// implementation always fell through to defaultMsg here.
			const nestedFailure = {
				success: false,
				error: {
					message: 'Volunteers must be at least 21 years old (current age: 18)',
					code: 'AGE_REQUIREMENT_NOT_MET'
				}
			};
			expect(utils.getErrorMessage(nestedFailure, 'Submission failed')).toBe(
				'Volunteers must be at least 21 years old (current age: 18)'
			);
		});

		test('extracts a plain string "error" as a last resort (a hand-rolled dict, not an OperationResult)', () => {
			// A real OperationResult never emits this shape -- `to_dict(nested=False)`
			// is exercised nowhere in production, only in this app's own tests --
			// but plenty of hand-rolled `{success, error, message}` dicts exist
			// elsewhere in the app, and `error` here is a bare string, which is
			// legitimately ambiguous (message vs. machine code). It is checked
			// last, after `message`, precisely because of that ambiguity.
			const handRolled = { success: false, error: 'Legacy failure text', errors: [] };
			expect(utils.getErrorMessage(handRolled, 'default')).toBe('Legacy failure text');
		});

		test('a populated errors[] wins over an ambiguous string "error" (precedence)', () => {
			const msg = { success: false, error: 'permission_denied', errors: ['Field a', 'Field b'] };
			expect(utils.getErrorMessage(msg, 'd')).toBe('Field a; Field b');
		});

		test('a translated "message" wins over a machine-readable string "error" code', () => {
			// Real shape from verenigingen/api/document_portal.py: {success:false,
			// error:"permission_denied", message:_("You do not have permission...")}.
			// The object-shaped `error` branch above must not fire for a string
			// `error`, or a board member would see the raw code instead of the
			// translated sentence.
			const msg = { success: false, error: 'permission_denied', message: 'You do not have permission.' };
			expect(utils.getErrorMessage(msg, 'd')).toBe('You do not have permission.');
		});

		test('a success-flagged object is never mined for an unrelated "error" field', () => {
			// Real shape from verenigingen/utils/security/csrf_protection.py:
			// {success:true, valid:false, error:str(e), message:"CSRF token
			// validation failed"}. This function is only asked for an error
			// message on a genuine failure; when success is true, `error` must
			// not outrank `message`.
			const msg = {
				success: true,
				valid: false,
				error: 'Traceback (most recent call last)...',
				message: 'CSRF token validation failed'
			};
			expect(utils.getErrorMessage(msg, 'd')).toBe('CSRF token validation failed');
		});

		test('joins error.errors[] when the nested error object has no message', () => {
			// Defensive branch: OperationResult.fail() always sets error.message
			// (defaulting to "Operation failed"), so a genuine OperationResult
			// failure never reaches this, but a hand-rolled dict following the
			// same nested shape and omitting "message" should still surface its
			// per-field detail rather than falling through to the default.
			const msg = { success: false, error: { errors: ['Email required', 'Name required'] } };
			expect(utils.getErrorMessage(msg, 'd')).toBe('Email required; Name required');
		});
	});

	describe('isSuccessResult / isFailureResult', () => {
		test('distinguishes success from failure envelopes', () => {
			expect(utils.isSuccessResult({ success: true })).toBe(true);
			expect(utils.isSuccessResult({ success: false })).toBe(false);
			expect(utils.isFailureResult({ success: false })).toBe(true);
			expect(utils.isFailureResult({ success: true })).toBe(false);
		});

		test('returns falsy for non-envelopes', () => {
			expect(utils.isSuccessResult(null)).toBeFalsy();
			expect(utils.isSuccessResult('str')).toBeFalsy();
			expect(utils.isFailureResult(undefined)).toBeFalsy();
		});
	});

	describe('handleOperationResult', () => {
		test('invokes onSuccess with the data payload for a success envelope', () => {
			const onSuccess = jest.fn();
			const onFailure = jest.fn();
			const envelope = { success: true, data: { id: 1 } };
			utils.handleOperationResult(envelope, { onSuccess, onFailure });
			expect(onSuccess).toHaveBeenCalledWith({ id: 1 }, envelope);
			expect(onFailure).not.toHaveBeenCalled();
		});

		test('invokes onFailure with the message for a failed envelope', () => {
			const onFailure = jest.fn();
			utils.handleOperationResult({ success: false, message: 'denied' }, { onFailure });
			expect(onFailure).toHaveBeenCalledWith('denied', { success: false, message: 'denied' });
		});

		test('failed envelope without message uses a generic failure text', () => {
			const onFailure = jest.fn();
			utils.handleOperationResult({ success: false }, { onFailure });
			expect(onFailure).toHaveBeenCalledWith('Operation failed', { success: false });
		});

		test('routes legacy responses to onLegacy when provided', () => {
			const onLegacy = jest.fn();
			const onSuccess = jest.fn();
			utils.handleOperationResult({ plain: true }, { onLegacy, onSuccess });
			expect(onLegacy).toHaveBeenCalledWith({ plain: true });
			expect(onSuccess).not.toHaveBeenCalled();
		});

		test('legacy response with no onLegacy is treated as success', () => {
			const onSuccess = jest.fn();
			utils.handleOperationResult('legacy', { onSuccess });
			expect(onSuccess).toHaveBeenCalledWith('legacy');
		});

		test('tolerates being called with no options object', () => {
			expect(() => utils.handleOperationResult({ success: true, data: 1 })).not.toThrow();
		});
	});

	describe('formatLoadedInvoicesAlert (#1219)', () => {
		test('plain "Loaded N invoices" when nothing was truncated', () => {
			const result = utils.formatLoadedInvoicesAlert(5, 5);
			expect(result.message).toBe('Loaded 5 invoices');
			expect(result.indicator).toBe('green');
		});

		test('plain message when totalEligible is not a number (legacy/absent response key)', () => {
			const result = utils.formatLoadedInvoicesAlert(5, undefined);
			expect(result.message).toBe('Loaded 5 invoices');
			expect(result.indicator).toBe('green');
		});

		test('truncation message when totalEligible exceeds the loaded count', () => {
			const result = utils.formatLoadedInvoicesAlert(2, 3);
			expect(result.message).toContain('2');
			expect(result.message).toContain('3');
			expect(result.message).not.toBe('Loaded 2 invoices');
			expect(result.indicator).toBe('orange');
		});

		test('plain message when totalEligible equals the loaded count (not "> loadedCount")', () => {
			const result = utils.formatLoadedInvoicesAlert(4, 4);
			expect(result.message).toBe('Loaded 4 invoices');
			expect(result.indicator).toBe('green');
		});

		test('plain message when totalEligible is somehow less than loaded (defensive, never truncated)', () => {
			const result = utils.formatLoadedInvoicesAlert(4, 1);
			expect(result.message).toBe('Loaded 4 invoices');
			expect(result.indicator).toBe('green');
		});
	});

	describe('backward-compatible window globals', () => {
		test('exposes escapeHtml / unwrapOperationResult / getErrorMessage on window', () => {
			expect(window.escapeHtml).toBe(utils.escapeHtml);
			expect(window.unwrapOperationResult).toBe(utils.unwrapOperationResult);
			expect(window.getErrorMessage).toBe(utils.getErrorMessage);
		});

		test('exposes parseDonorExistsResponse on window', () => {
			expect(window.parseDonorExistsResponse).toBe(utils.parseDonorExistsResponse);
		});
	});

	describe('parseDonorExistsResponse (#1400)', () => {
		// Real wire shapes, taken from `check_donor_exists`'s OperationResult.to_dict()
		// output (empirically confirmed via real dispatch on test_site_2, not
		// synthesised): donor_name/donor_display_name live under `data`,
		// exists/ambiguous live under `meta` -- never at the top level.

		test('no donor found: status "none", no donor name', () => {
			const message = {
				success: true,
				timestamp: '2026-09-25 23:48:41.999885',
				data: null,
				meta: { exists: false }
			};
			expect(utils.parseDonorExistsResponse(message)).toEqual({ status: 'none', donorName: null });
		});

		test('donor exists: status "exists", donor name read from data (not top-level)', () => {
			const message = {
				success: true,
				timestamp: '2026-09-25 23:48:53.208053',
				data: { donor_name: 'DN-26-00057', donor_display_name: 'Probe Donor 1400' },
				meta: { exists: true }
			};
			expect(utils.parseDonorExistsResponse(message)).toEqual({
				status: 'exists',
				donorName: 'DN-26-00057'
			});
		});

		test('the previous (flat) reads are undefined against the real envelope -- proves the bug', () => {
			const message = {
				success: true,
				data: { donor_name: 'DN-26-00057', donor_display_name: 'Probe Donor 1400' },
				meta: { exists: true }
			};
			// This is exactly what the old member.js code read: r.message.exists /
			// r.message.donor_name. Both are undefined, which is why the "existing
			// donor" branch never fired.
			expect(message.exists).toBeUndefined();
			expect(message.donor_name).toBeUndefined();
		});

		test('ambiguous match (#1389): status "ambiguous", never a null/undefined donor name treated as real', () => {
			const message = {
				success: true,
				data: { donor_name: null, donor_display_name: null },
				meta: { exists: true, ambiguous: true, ambiguous_count: 2 }
			};
			expect(utils.parseDonorExistsResponse(message)).toEqual({ status: 'ambiguous', donorName: null });
		});

		test('failed OperationResult: fails closed to "none" (Create branch), not "exists"', () => {
			const message = {
				success: false,
				error: { message: 'Failed to check donor existence: boom' }
			};
			expect(utils.parseDonorExistsResponse(message)).toEqual({ status: 'none', donorName: null });
		});

		test('member not found: still "none" (member_not_found is metadata, not exists)', () => {
			const message = {
				success: true,
				data: null,
				meta: { member_not_found: true }
			};
			expect(utils.parseDonorExistsResponse(message)).toEqual({ status: 'none', donorName: null });
		});

		test('missing/malformed message: "none", never throws', () => {
			expect(utils.parseDonorExistsResponse(null)).toEqual({ status: 'none', donorName: null });
			expect(utils.parseDonorExistsResponse(undefined)).toEqual({ status: 'none', donorName: null });
			expect(utils.parseDonorExistsResponse('unexpected string')).toEqual({
				status: 'none',
				donorName: null
			});
			expect(utils.parseDonorExistsResponse({})).toEqual({ status: 'none', donorName: null });
		});

		test('exists=true but no meaningful donor_name in data: does not report "exists" with an empty name', () => {
			const message = {
				success: true,
				data: { donor_name: '', donor_display_name: '' },
				meta: { exists: true }
			};
			expect(utils.parseDonorExistsResponse(message)).toEqual({ status: 'none', donorName: null });
		});
	});
	describe('getHttpErrorMessage (#2231)', () => {
		const TRACE = 'Traceback (most recent call last):\n  File "apps/frappe/frappe/app.py", line 133';
		const NOT_LINKED = 'Your account is not linked to a membership. Please contact the office to have it linked.';

		test('never returns the raw traceback carried in exc', () => {
			const out = utils.getHttpErrorMessage({ exc: JSON.stringify([TRACE]) }, 'Failed');
			expect(out).toBe('Failed');
			expect(out).not.toContain('Traceback');
		});

		test('the strict self-service refusal reads as the not-linked sentence', () => {
			const body = {
				exc_type: 'PermissionError',
				exception:
					'verenigingen.utils.error_handling.PermissionError: Access denied: No member record found for user. Self-service operations require valid member account.',
				exc: JSON.stringify([TRACE])
			};
			expect(utils.getHttpErrorMessage(body, 'Failed')).toBe(NOT_LINKED);
		});

		test('prefers the _server_messages text, with markup stripped', () => {
			const body = {
				_server_messages: JSON.stringify([JSON.stringify({ message: 'Chapter <b>X</b> is closed' })]),
				exception: 'frappe.exceptions.ValidationError: other',
				exc: JSON.stringify([TRACE])
			};
			expect(utils.getHttpErrorMessage(body, 'Failed')).toBe('Chapter X is closed');
		});

		test('falls back to the exception line without its module.Class prefix', () => {
			const body = { exception: 'frappe.exceptions.ValidationError: Introduction is required', exc: TRACE };
			expect(utils.getHttpErrorMessage(body, 'Failed')).toBe('Introduction is required');
		});

		test('a non-object body yields the fallback', () => {
			expect(utils.getHttpErrorMessage(null, 'Failed')).toBe('Failed');
		});

		// CodeQL js/incomplete-multi-character-sanitization: a single-pass tag regex leaves markup behind.
		const viaServerMessage = (message) =>
			utils.getHttpErrorMessage({ _server_messages: JSON.stringify([JSON.stringify({ message })]) }, 'Failed');

		test('nested tags cannot reassemble into a tag after stripping', () => {
			const out = viaServerMessage('<scr<script>ipt>alert(1)</scr</script>ipt>');
			expect(out).not.toMatch(/<\s*\/?\s*script/i);
			expect(out).not.toContain('<');
		});

		test('an img onerror tag is removed, not passed through', () => {
			const out = viaServerMessage('Closed <img src=x onerror=alert(1)> today');
			expect(out).toBe('Closed  today');
			expect(out).not.toMatch(/onerror/i);
		});

		test('entity-encoded markup is not decoded into markup', () => {
			const out = viaServerMessage('&lt;script&gt;alert(1)&lt;/script&gt;Closed');
			expect(out).not.toContain('<');
			expect(out).not.toMatch(/script/i);
			expect(out).toContain('Closed');
		});

		test('markup encoded three times is still removed, however deep the encoding', () => {
			const out = viaServerMessage('&amp;amp;lt;img src=x onerror=alert(1)&amp;amp;gt;Closed');
			expect(out).not.toMatch(/<[a-z/!]/i);
			expect(out).not.toMatch(/onerror/i);
		});

		test('text still changing after the pass limit yields the caller fallback, never a half-decoded string', () => {
			let encoded = 'Tom & Jerry';
			for (let i = 0; i < 6; i++) {
				encoded = encoded.replace(/&/g, '&amp;');
			}
			expect(viaServerMessage(encoded)).toBe('Failed');
		});

		test('an unterminated tag is dropped, so a later ">" in a template cannot complete it', () => {
			// The old /<[^>]*>/ needs a closing ">" and leaves these untouched.
			expect(viaServerMessage('Closed <img src=x onerror=alert(1)')).not.toMatch(/<|onerror/i);
			expect(viaServerMessage('Closed <script src=//evil')).not.toMatch(/<|script/i);
			expect(viaServerMessage('<scr<script')).not.toContain('<');
		});

		test('the exception-line path is sanitised the same way', () => {
			const out = utils.getHttpErrorMessage(
				{ exception: 'frappe.exceptions.ValidationError: <scr<script>ipt>alert(1)</scr</script>ipt>Oops' },
				'Failed'
			);
			expect(out).not.toContain('<');
			expect(out).toContain('Oops');
		});

		test('plain text with a bare less-than sign is kept readable', () => {
			expect(viaServerMessage('Amount must be < 100')).toBe('Amount must be < 100');
		});
	});

	describe('csvCell (#3829)', () => {
		test('wraps a plain value in quotes', () => {
			expect(utils.csvCell('Jan')).toBe('"Jan"');
		});
		test('doubles embedded quotes (RFC 4180)', () => {
			expect(utils.csvCell('say "hi"')).toBe('"say ""hi"""');
		});
		test.each(['=SUM(A1)', '+1', '-1', '@cmd', '\tx', '\rx'])(
			'prefixes a formula-leading value %p with an apostrophe',
			(v) => {
				expect(utils.csvCell(v)).toBe(`"'${v}"`);
			}
		);
		test('leaves a value with a formula character later in the text alone', () => {
			expect(utils.csvCell('a=b')).toBe('"a=b"');
		});
		test('null and undefined become an empty cell; numbers are stringified', () => {
			expect(utils.csvCell(null)).toBe('""');
			expect(utils.csvCell(undefined)).toBe('""');
			expect(utils.csvCell(0)).toBe('"0"');
		});
	});

	// frappe.utils.escape_html / html2text, copied from frappe/public/js/frappe/utils/utils.js: the
	// helpers under test delegate the final escape to them, so the stubs must behave like the real ones.
	describe('frappe-backed text helpers', () => {
		let saved;
		beforeAll(() => {
			saved = global.frappe.utils;
			const mapping = {
				'&': '&amp;',
				'<': '&lt;',
				'>': '&gt;',
				'"': '&quot;',
				"'": '&#39;',
				'`': '&#x60;',
				'=': '&#x3D;'
			};
			global.frappe.utils = {
				escape_html: (txt) => (txt == null ? '' : String(txt).replace(/[&<>"'`=]/g, (c) => mapping[c] || c)),
				html2text: (html) => new DOMParser().parseFromString(html, 'text/html').body.textContent
			};
		});
		afterAll(() => {
			global.frappe.utils = saved;
		});

		describe('escapeTextOnce', () => {
			test('raw markup is escaped', () => {
				expect(utils.escapeTextOnce('<b>x</b> & "y"')).toBe('&lt;b&gt;x&lt;/b&gt; &amp; &quot;y&quot;');
			});

			test('already-encoded text is decoded once, then escaped once (not double-encoded, not double-decoded)', () => {
				expect(utils.escapeTextOnce('&lt;b&gt; &amp; co')).toBe('&lt;b&gt; &amp; co');
				// &amp;lt; is the literal text "&lt;": one decode gives "&lt;", which escapes to "&amp;lt;".
				expect(utils.escapeTextOnce('&amp;lt;')).toBe('&amp;lt;');
			});

			test.each([
				['&amp;', '&amp;'],
				['&lt;', '&lt;'],
				['&gt;', '&gt;'],
				['&quot;', '&quot;'],
				['&apos;', '&#39;'],
				['&#39;', '&#39;'],
				['&#x27;', '&#39;'],
				['&#x60;', '&#x60;'],
				['&#x3d;', '&#x3D;'],
				['&AMP;', '&amp;']
			])('decodes the known entity %p once and re-escapes it to %p', (entity, expected) => {
				expect(utils.escapeTextOnce(entity)).toBe(expected);
			});

			test('a decoded entity cannot become live markup', () => {
				expect(utils.escapeTextOnce('&lt;script&gt;alert(1)&lt;/script&gt;')).not.toContain('<');
			});

			test.each(['&copy;', '&nbsp;', '&lt', '&#169;', '&unknown;'])(
				'text that only looks like an entity (%p) is kept as typed, with its ampersand escaped',
				(text) => {
					expect(utils.escapeTextOnce(text)).toBe(text.replace(/&/g, '&amp;'));
				}
			);

			test('null, undefined and the empty string give the empty string', () => {
				expect(utils.escapeTextOnce(null)).toBe('');
				expect(utils.escapeTextOnce(undefined)).toBe('');
				expect(utils.escapeTextOnce('')).toBe('');
			});

			test('numbers (including 0) are stringified', () => {
				expect(utils.escapeTextOnce(42)).toBe('42');
				expect(utils.escapeTextOnce(0)).toBe('0');
			});
		});

		describe('editorTextAsEscapedText', () => {
			test('block ends and <br> become line breaks and the tags are dropped', () => {
				expect(utils.editorTextAsEscapedText('<p>one</p><div>two</div>three<br>four<br/>five')).toBe(
					'one\ntwo\nthree\nfour\nfive'
				);
			});

			test('markup is kept as inert text only: scripts and handlers do not survive as tags', () => {
				const out = utils.editorTextAsEscapedText(
					'<p>hi</p><img src=x onerror=alert(1)><script>alert(2)</script>'
				);
				expect(out).not.toContain('<');
				expect(out).toContain('hi');
			});

			test('encoded markup in the editor value is shown as text, escaped', () => {
				expect(utils.editorTextAsEscapedText('<p>a &lt;b&gt; c</p>')).toBe('a &lt;b&gt; c');
			});

			test('null, undefined and the empty string give the empty string; numbers are text', () => {
				expect(utils.editorTextAsEscapedText(null)).toBe('');
				expect(utils.editorTextAsEscapedText(undefined)).toBe('');
				expect(utils.editorTextAsEscapedText('')).toBe('');
				expect(utils.editorTextAsEscapedText(7)).toBe('7');
			});
		});
	});

	describe('getHttpErrorMessage: a _server_messages entry that is not JSON', () => {
		test('is used as the message text', () => {
			const body = { _server_messages: JSON.stringify(['Plain refusal text']) };
			expect(utils.getHttpErrorMessage(body, 'Failed')).toBe('Plain refusal text');
		});
	});
});
