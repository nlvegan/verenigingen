/**
 * @fileoverview Form handlers that named fields their DocType does not have (issue #4661).
 *
 * Each shipped script is evaluated in a vm with the framework edge stubbed, and its real
 * handlers are driven. The DocType JSON decides which fields exist, not this file.
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const APP = path.join(__dirname, '../..');

function loadFormScript(relPath, frappeExtra = {}) {
	const byDoctype = {};
	const ctx = {
		frappe: {
			ui: { form: { on: (dt, h) => Object.assign((byDoctype[dt] = byDoctype[dt] || {}), h) } },
			...frappeExtra
		},
		__: (t) => t,
		locals: {},
		setTimeout: (fn) => fn(),
		console
	};
	vm.createContext(ctx);
	vm.runInContext(fs.readFileSync(path.join(APP, relPath), 'utf8'), ctx);
	return { byDoctype, ctx };
}

function doctypeJson(relPath) {
	return JSON.parse(fs.readFileSync(path.join(APP, relPath), 'utf8'));
}

describe('MijnRood Sync Settings: document type options (#4661)', () => {
	const DIR = 'mijnrood_sync/doctype/mijnrood_sync_settings/mijnrood_sync_settings';

	test('onload puts the category options on the folder mapping grid the form has', () => {
		const { byDoctype } = loadFormScript(`${DIR}.js`, {
			call: ({ method, callback }) => {
				expect(method).toBe('verenigingen.utils.document_categories.get_document_category_options');
				callback({ message: 'Policy\nOther' });
			}
		});
		// One grid per Table field of the real DocType, as the form builds fields_dict.
		const fields_dict = {};
		const updates = [];
		doctypeJson(`${DIR}.json`)
			.fields.filter((df) => df.fieldtype === 'Table')
			.forEach((df) => {
				fields_dict[df.fieldname] = {
					grid: { update_docfield_property: (...args) => updates.push([df.options, ...args]) }
				};
			});

		byDoctype['MijnRood Sync Settings'].onload({ fields_dict });

		expect(updates).toEqual([['MijnRood Document Folder Mapping', 'document_type', 'options', '\nPolicy\nOther']]);
	});
});

describe('Volunteer Assignment rows: the grid they refresh (#4661)', () => {
	test('both handlers refresh the Volunteer table that holds the rows', () => {
		const { byDoctype, ctx } = loadFormScript('verenigingen/doctype/volunteer_assignment/volunteer_assignment.js', {
			model: { set_value: () => {} }
		});
		const table = doctypeJson('verenigingen/doctype/volunteer/volunteer.json').fields.find(
			(df) => df.options === 'Volunteer Assignment'
		).fieldname;
		ctx.locals['Volunteer Assignment'] = { row1: { assignment_type: 'Team', reference_doctype: 'Team' } };
		const rowRefresh = jest.fn();
		const frm = {
			refresh_field: jest.fn(),
			fields_dict: { [table]: { grid: { grid_rows_by_docname: { row1: { refresh_field: rowRefresh } } } } }
		};

		byDoctype['Volunteer Assignment'].assignment_type(frm, 'Volunteer Assignment', 'row1');
		byDoctype['Volunteer Assignment'].reference_doctype(frm, 'Volunteer Assignment', 'row1');

		expect(frm.refresh_field.mock.calls).toEqual([[table], [table]]);
		expect(rowRefresh).toHaveBeenCalledWith('reference_name');
	});
});

describe('SEPA Mandate Usage: mandate details (#4661)', () => {
	test('selecting a mandate fills the notes and writes no other field', () => {
		const { byDoctype } = loadFormScript('verenigingen_payments/doctype/sepa_mandate_usage/sepa_mandate_usage.js', {
			db: {
				get_value: (_dt, _name, _fields, callback) =>
					callback({ mandate_id: 'M-1', member: 'MEM-1', status: 'Active' })
			}
		});
		const frm = { doc: { reference_doctype: 'SEPA Mandate', reference_name: 'SM-1' }, set_value: jest.fn() };

		byDoctype['SEPA Mandate Usage'].reference_name(frm);

		expect(frm.set_value.mock.calls).toEqual([['notes', 'Mandate ID: M-1, Member: MEM-1, Status: Active']]);
	});
});

describe('removed handlers leave the live ones working (#4661)', () => {
	test('SEPA Audit Log refresh still locks the record and links the batch', () => {
		const { byDoctype } = loadFormScript('verenigingen_payments/doctype/sepa_audit_log/sepa_audit_log.js');
		const frm = {
			doc: {
				reference_doctype: 'Direct Debit Batch',
				reference_name: 'DDB-1',
				compliance_status: 'Failed'
			},
			is_new: () => false,
			set_read_only: jest.fn(),
			add_custom_button: jest.fn()
			// No set_indicator_label: Frappe's Form has no such method, so calling it would throw.
		};

		byDoctype['SEPA Audit Log'].refresh(frm);

		expect(frm.set_read_only).toHaveBeenCalledTimes(1);
		expect(frm.add_custom_button.mock.calls.map((c) => c[0])).toEqual(['View Batch']);
	});

	test.each([
		['Membership Type', 'membership_type', 'allow_auto_renewal'],
		['Membership', 'membership', 'payment_method'],
		['SEPA Audit Log', '../../verenigingen_payments/doctype/sepa_audit_log', 'transaction_reference']
	])('%s registers no handler for a field it does not have', (doctype, dir, field) => {
		const base = path.join('verenigingen/doctype', dir, path.basename(dir));
		const { byDoctype } = loadFormScript(`${base}.js`);

		expect(doctypeJson(`${base}.json`).fields.map((df) => df.fieldname)).not.toContain(field);
		expect(Object.keys(byDoctype[doctype])).not.toContain(field);
		expect(typeof byDoctype[doctype].refresh).toBe('function');
	});
});
