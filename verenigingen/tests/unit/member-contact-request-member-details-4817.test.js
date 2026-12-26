/**
 * @fileoverview Member Contact Request form: choosing a member must leave the name, email and
 * phone that fetch_from filled in alone (#4817). A `member` handler used to copy them from three
 * Member fields that do not exist, which blanked them on screen until the save.
 *
 * Frappe itself is not available here, so its fetch is stood in for by the DocType's own
 * fetch_from settings; that they name real Member fields is checked against member.json.
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const DOCTYPES = path.join(__dirname, '../../verenigingen/doctype');
const read = (doctype, ext) => fs.readFileSync(path.join(DOCTYPES, doctype, `${doctype}.${ext}`), 'utf8');

const MEMBER = { name: 'M-1', full_name: 'Test Person', email: 'test@example.com', contact_number: '0612345678' };

function loadHandlers() {
	const handlers = {};
	const ctx = {
		frappe: {
			ui: { form: { on: (_dt, h) => Object.assign(handlers, h) } },
			db: { get_doc: () => Promise.resolve(MEMBER) }
		},
		__: (t) => t
	};
	vm.createContext(ctx);
	vm.runInContext(read('member_contact_request', 'js'), ctx);
	return handlers;
}

test('choosing a member fills name, email and phone, and the form script leaves them alone', async () => {
	const memberFields = JSON.parse(read('member', 'json')).fields.map((df) => df.fieldname);
	const doc = { member: MEMBER.name };
	for (const df of JSON.parse(read('member_contact_request', 'json')).fields) {
		const [link, source] = (df.fetch_from || '').split('.');
		if (link === 'member') {
			expect(memberFields).toContain(source);
			doc[df.fieldname] = MEMBER[source];
		}
	}
	const fetched = { member: 'M-1', member_name: 'Test Person', email: 'test@example.com', phone: '0612345678' };
	expect(doc).toEqual(fetched);

	const handlers = loadHandlers();
	expect(handlers.refresh).toBeDefined();
	const frm = {
		doc,
		set_value: (field, value) => {
			doc[field] = value;
		}
	};
	if (handlers.member) {
		handlers.member(frm);
		await new Promise((resolve) => setTimeout(resolve, 0));
	}
	expect(doc).toEqual(fetched);
});
