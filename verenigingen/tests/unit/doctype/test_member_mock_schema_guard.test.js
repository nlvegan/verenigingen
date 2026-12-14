/* eslint-env jest */
/**
 * @fileoverview Guard for #1186: Member mock docs must not carry fields that
 * are absent from member.json (see setup/member-schema-guard.js).
 */

const fs = require('fs');
const path = require('path');
const {
	REPO_ROOT,
	EXTRA_MEMBER_FILES,
	memberFieldnames,
	memberDocFieldRefs,
	phantomMemberFields,
	memberBoundFiles
} = require('../../setup/member-schema-guard');

// domain-test-builders.js serves every doctype; only this builder is Member's.
const BUILDERS_FILE = 'verenigingen/tests/setup/domain-test-builders.js';

function sliceOfMemberBuilder(src) {
	const start = src.indexOf('createMembershipTests() {');
	const end = src.indexOf('/**', start);
	return src.slice(start, end);
}

describe('Member mock docs only use fields that exist on Member (#1186, #3292)', () => {
	memberBoundFiles().forEach((rel) => {
		it(`${rel} has no phantom Member fields`, () => {
			const src = fs.readFileSync(path.join(REPO_ROOT, rel), 'utf8');
			const found = phantomMemberFields(src).map((r) => `${rel}:${r.line} ${r.field} (${r.via})`);

			expect(found).toEqual([]);
		});
	});

	it('the Member builder in domain-test-builders.js has no phantom Member fields', () => {
		const slice = sliceOfMemberBuilder(fs.readFileSync(path.join(REPO_ROOT, BUILDERS_FILE), 'utf8'));

		expect(slice).toContain("'should validate required fields for active members'");
		expect(phantomMemberFields(slice).map((r) => `${r.field} (${r.via})`)).toEqual([]);
	});

	it('discovers the jest tests that load the Member controller (control: not an empty scan)', () => {
		const files = memberBoundFiles();

		expect(files).toContain('verenigingen/tests/unit/doctype/test_member_controller_refactored.test.js');
		expect(files).toContain('verenigingen/tests/unit/doctype/test_member_fee_history_button.test.js');
		EXTRA_MEMBER_FILES.forEach((f) => expect(files).toContain(f));
		expect(files).not.toContain('verenigingen/tests/unit/doctype/test_volunteer_controller.test.js');
	});

	describe('the scanner itself', () => {
		const fields = memberFieldnames();

		it('knows real Member fields (control: scan has something to compare against)', () => {
			expect(fields.has('birth_date')).toBe(true);
			expect(fields.has('current_membership_plan')).toBe(true);
			expect(fields.has('primary_chapter')).toBe(false);
		});

		it('flags a phantom key planted in each syntax the files use', () => {
			const planted = [
				"frm.doc.member_number = 'X';",
				'getControllerTest().mockForm.doc.is_volunteer = 1;',
				"cy.fill_frappe_field('auto_renewal', true);",
				"frm = createMockForm({\n\tdoc: {\n\t\tfirst_name: 'Jan',\n\t\tphone: '1'\n\t}\n});",
				"const memberConfig = {\n\tdefaultDoc: {\n\t\tpostal_code: '1012 AB'\n\t}\n};"
			];
			const expected = ['member_number', 'is_volunteer', 'auto_renewal', 'phone', 'postal_code'];

			planted.forEach((src, i) => {
				expect(phantomMemberFields(src, fields).map((r) => r.field)).toEqual([expected[i]]);
			});
		});

		it('does not flag real fields or nested payload keys (control)', () => {
			const src = [
				"frm.doc.birth_date = '1990-01-01';",
				'frm.doc.__islocal = 0;',
				"cy.fill_frappe_field('first_name', 'Jan');",
				"frm = createMockForm({\n\tdoc: {\n\t\tname: 'MEM-1',\n\t\tsepa_mandates: [{\n\t\t\tsepa_mandate: 'S-1'\n\t\t}]\n\t}\n});"
			].join('\n');

			expect(memberDocFieldRefs(src).length).toBeGreaterThanOrEqual(5);
			expect(phantomMemberFields(src, fields)).toEqual([]);
		});

		describe('access shapes added for #3292 (each: phantom caught, real field passes)', () => {
			const phantomOf = (src) => phantomMemberFields(src, fields).map((r) => r.field);
			const SHAPES = {
				'bracket access frm.doc["x"]': ["frm.doc['pincode'] = 1;", "frm.doc['birth_date'] = 1;"],
				'frm.set_value("x", v)': [
					"frm.set_value('payment_status', 'Paid');",
					"frm.set_value('birth_date', 'd');"
				],
				'frm.set_value({x: v})': [
					"frm.set_value({ pincode: '1', first_name: 'J' });",
					"frm.set_value({ first_name: 'J' });"
				],
				'frm.fields_dict.x': ['if (frm.fields_dict.engagement_score) {}', 'if (frm.fields_dict.first_name) {}'],
				'frm.fields_dict["x"]': ["frm.fields_dict['engagement_score'];", "frm.fields_dict['first_name'];"],
				'mock fields_dict map': [
					'const f = { fields_dict: { engagement_score: {}, first_name: {} } };',
					'const f = { fields_dict: { first_name: {} } };'
				],
				'alias const d = frm.doc': [
					'const d = frm.doc; d.pincode = 1;',
					'const d = frm.doc; d.birth_date = 1;'
				],
				'alias of an alias': [
					'const d = frm.doc; const e = d; e.pincode = 1;',
					'const d = frm.doc; const e = d; e.birth_date = 1;'
				],
				'alias via mockForm chain': [
					'const d = getControllerTest().mockForm.doc; d.pincode = 1;',
					'const d = getControllerTest().mockForm.doc; d.birth_date = 1;'
				],
				'destructuring const {x} = frm.doc': [
					'const { pincode, first_name } = frm.doc;',
					'const { first_name } = frm.doc;'
				],
				'Object.assign(frm.doc, {...})': [
					"Object.assign(frm.doc, { pincode: 1, first_name: 'J' });",
					"Object.assign(frm.doc, { first_name: 'J' });"
				],
				'Object.assign(alias, {...})': [
					'const d = frm.doc; Object.assign(d, { pincode: 1 });',
					"const d = frm.doc; Object.assign(d, { first_name: 'J' });"
				],
				'second key on a one-line doc literal': [
					"frm = createMockForm({ doc: { first_name: 'J', pincode: 1 } });",
					"frm = createMockForm({ doc: { first_name: 'J', last_name: 'B' } });"
				],
				'quoted key in a doc literal': [
					"frm = { doc: { 'pincode': 1 } };",
					"frm = { doc: { 'first_name': 1 } };"
				]
			};

			Object.entries(SHAPES).forEach(([shape, [phantomSrc, realSrc]]) => {
				it(`${shape}`, () => {
					expect(phantomOf(phantomSrc)).toEqual([
						expect.stringMatching(/^(pincode|payment_status|engagement_score)$/)
					]);
					expect(memberDocFieldRefs(realSrc).length).toBeGreaterThanOrEqual(1); // control sees the access
					expect(phantomOf(realSrc)).toEqual([]);
				});
			});

			it('does not flag other receivers (control: a non-form object with the same keys)', () => {
				expect(
					phantomOf(
						"other.doc.pincode = 1; const x = { fields_dict_like: { pincode: 1 } }; other.set_value('pincode', 1);"
					)
				).toEqual([]);
			});

			it('reports the line of the offending key on a multi-line source', () => {
				const refs = phantomMemberFields("const a = 1;\nconst d = frm.doc;\nd['pincode'] = 2;", fields);

				expect(refs.map((r) => [r.field, r.line])).toEqual([['pincode', 3]]);
			});
		});
	});
});
