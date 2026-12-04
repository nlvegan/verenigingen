/**
 * Scan: no Jest mock/factory may use the stale `mandate_date` key for a SEPA Mandate.
 * The real SEPA Mandate field is `sign_date` (#1269). `mandate_date` survives only as
 * the key returned by get_invoice_mandate_info, in the files allowlisted below.
 */
const fs = require('fs');
const path = require('path');

const TESTS_ROOT = path.resolve(__dirname, '..');
const STALE_KEY = /\bmandate_date\b/;

// Files whose `mandate_date` is the real get_invoice_mandate_info response key,
// not a SEPA Mandate field.
const ALLOWED = new Set([
	'frontend/doctypes/direct-debit-batch.test.js',
	'unit/doctype/test_direct_debit_batch_load_invoices_failure.test.js'
]);

function listJsFiles(dir) {
	return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
		const full = path.join(dir, entry.name);
		if (entry.isDirectory()) return entry.name === 'node_modules' ? [] : listJsFiles(full);
		return entry.name.endsWith('.js') ? [full] : [];
	});
}

function staleLines(source) {
	return source
		.split('\n')
		.map((text, i) => ({ line: i + 1, text }))
		.filter((l) => STALE_KEY.test(l.text));
}

describe('SEPA Mandate Jest mocks use sign_date, not mandate_date (#1269)', () => {
	it('no non-allowlisted test file uses mandate_date', () => {
		const offenders = [];
		for (const file of listJsFiles(TESTS_ROOT)) {
			const rel = path.relative(TESTS_ROOT, file).split(path.sep).join('/');
			if (rel === 'unit/sepa-mandate-stale-key-scan.test.js' || ALLOWED.has(rel)) continue;
			for (const l of staleLines(fs.readFileSync(file, 'utf8'))) {
				offenders.push(`${rel}:${l.line}: ${l.text.trim()}`);
			}
		}
		expect(offenders).toEqual([]);
	});

	it('control: the matcher flags a stale key and not sign_date or mandate_sign_date', () => {
		expect(staleLines("doc.mandate_date = 'x';")).toHaveLength(1);
		expect(staleLines("doc.sign_date = 'x'; mandate_sign_date: 'y'")).toHaveLength(0);
	});

	it('control: allowlisted files still carry the key (drop the allowlist entry if not)', () => {
		for (const rel of ALLOWED) {
			const source = fs.readFileSync(path.join(TESTS_ROOT, rel), 'utf8');
			expect(staleLines(source).length).toBeGreaterThan(0);
		}
	});
});
