/**
 * Guard: Member mock docs may only carry fields that exist on Member.
 *
 * Mock forms are plain objects with no schema enforcement, so a test that
 * assigns `frm.doc.some_invented_field` can never fail. #1149 and #1186 found
 * test fixtures assigning names that are not in member.json (primary_chapter,
 * phone, member_number, is_volunteer, ...). This scans test sources for such
 * names so the next invented one is caught at review time.
 */
const fs = require('fs');
const path = require('path');

const REPO_ROOT = path.resolve(__dirname, '../../..');
const MEMBER_JSON = path.join(REPO_ROOT, 'verenigingen/verenigingen/doctype/member/member.json');

// Keys Frappe puts on every doc; not declared in a DocType's `fields`.
const STANDARD_DOC_KEYS = [
	'name',
	'doctype',
	'docstatus',
	'owner',
	'creation',
	'modified',
	'modified_by',
	'idx',
	'__islocal',
	'__unsaved'
];

function memberFieldnames() {
	const meta = JSON.parse(fs.readFileSync(MEMBER_JSON, 'utf8'));
	return new Set([...meta.fields.map((f) => f.fieldname), ...STANDARD_DOC_KEYS]);
}

// @babel/parser is not a direct devDependency; it is the parser of the
// declared @babel/core, so it is always installed next to it.
const { parse } = require('@babel/parser');

// Last name of a receiver chain: `a.b.mockForm` -> 'mockForm', `f()` -> null.
function terminalName(node) {
	if (node.type === 'Identifier') return node.name;
	if (node.type === 'MemberExpression' && !node.computed && node.property.type === 'Identifier') {
		return node.property.name;
	}
	return null;
}

const FORM_NAMES = new Set(['frm', 'mockForm']);

const isFormExpr = (n) => FORM_NAMES.has(terminalName(n));

// `<form>.doc`, or a variable that was assigned one.
function isDocExpr(n, aliases) {
	if (n.type === 'Identifier') return aliases.has(n.name);
	return n.type === 'MemberExpression' && !n.computed && terminalName(n) === 'doc' && isFormExpr(n.object);
}

// Static name of a property key / computed access: `x`, `'x'`, `["x"]`; else null.
function staticKey(node, computed) {
	if (!computed && node.type === 'Identifier') return node.name;
	if (node.type === 'StringLiteral') return node.value;
	return null;
}

function objectKeys(obj) {
	return obj.properties
		.filter((p) => p.type === 'ObjectProperty' || p.type === 'ObjectMethod')
		.map((p) => ({ key: staticKey(p.key, p.computed), node: p }))
		.filter((k) => k.key);
}

function walk(node, visit) {
	if (!node || typeof node.type !== 'string') return;
	visit(node);
	for (const key of Object.keys(node)) {
		if (key === 'loc' || key === 'leadingComments' || key === 'trailingComments') continue;
		const child = node[key];
		if (Array.isArray(child)) child.forEach((c) => walk(c, visit));
		else if (child && typeof child === 'object') walk(child, visit);
	}
}

function parseSource(src) {
	return parse(src, { sourceType: 'unambiguous', errorRecovery: true, allowReturnOutsideFunction: true });
}

// Names bound to a form's doc: `const d = frm.doc`, `d = frm.doc`, repeated to
// a fixed point so `const e = d` is followed too.
function collectDocAliases(ast) {
	const aliases = new Set();
	let grew = true;
	while (grew) {
		grew = false;
		walk(ast, (n) => {
			const [target, value] =
				n.type === 'VariableDeclarator'
					? [n.id, n.init]
					: n.type === 'AssignmentExpression'
						? [n.left, n.right]
						: [];
			if (
				target &&
				value &&
				target.type === 'Identifier' &&
				isDocExpr(value, aliases) &&
				!aliases.has(target.name)
			) {
				aliases.add(target.name);
				grew = true;
			}
		});
	}
	return aliases;
}

/** Field names a test source puts on a Member doc: [{field, line, via}] */
function memberDocFieldRefs(src) {
	const ast = parseSource(src);
	const aliases = collectDocAliases(ast);
	const refs = [];
	const add = (field, node, via) => refs.push({ field, line: node.loc.start.line, via });
	const addKeys = (obj, via) => objectKeys(obj).forEach((k) => add(k.key, k.node, via));

	walk(ast, (n) => {
		if (n.type === 'MemberExpression') {
			const key = staticKey(n.property, n.computed);
			if (key && isDocExpr(n.object, aliases)) add(key, n, 'doc.<field>');
			// frm.fields_dict.x / frm.fields_dict['x']
			else if (key && n.object.type === 'MemberExpression' && terminalName(n.object) === 'fields_dict') {
				add(key, n, 'fields_dict.<field>');
			}
		} else if (
			n.type === 'VariableDeclarator' &&
			n.init &&
			n.id.type === 'ObjectPattern' &&
			isDocExpr(n.init, aliases)
		) {
			n.id.properties.forEach((p) => {
				const key = p.type === 'ObjectProperty' && staticKey(p.key, p.computed);
				if (key) add(key, p, 'doc destructure');
			});
		} else if (n.type === 'CallExpression') {
			callRefs(n, add, addKeys, aliases);
		} else if (n.type === 'ObjectProperty' && !n.computed && n.value.type === 'ObjectExpression') {
			const name = staticKey(n.key, false);
			if (name === 'doc' || name === 'defaultDoc') addKeys(n.value, 'doc literal');
			else if (name === 'fields_dict') addKeys(n.value, 'fields_dict literal');
		}
	});
	return refs;
}

function callRefs(call, add, addKeys, aliases) {
	const callee = call.callee;
	const first = call.arguments[0];
	const isMember = callee.type === 'MemberExpression' && !callee.computed;
	const method = isMember ? callee.property.name : callee.name;

	if (method === 'fill_frappe_field' && first && first.type === 'StringLiteral') {
		add(first.value, first, 'fill_frappe_field');
	} else if (method === 'set_value' && isMember && isFormExpr(callee.object) && first) {
		if (first.type === 'StringLiteral') add(first.value, first, 'set_value');
		else if (first.type === 'ObjectExpression') addKeys(first, 'set_value');
	} else if (method === 'assign' && isMember && terminalName(callee.object) === 'Object') {
		if (first && isDocExpr(first, aliases)) {
			call.arguments.slice(1).forEach((a) => a.type === 'ObjectExpression' && addKeys(a, 'Object.assign'));
		}
	}
}

function phantomMemberFields(src, fieldnames = memberFieldnames()) {
	return memberDocFieldRefs(src).filter((r) => !fieldnames.has(r.field));
}

// Member-bound = a jest test that loads the Member controller, i.e. names
// `doctype/member/member.js`. Discovered rather than listed so a new Member
// test is guarded the day it is written. Sources that do not name the path
// (Cypress specs, the dead frontend/unit specs) are listed in EXTRA_MEMBER_FILES.
const DISCOVERY_ROOT = 'verenigingen/tests/unit';
const MEMBER_CONTROLLER_PATH = 'doctype/member/member.js';
const EXTRA_MEMBER_FILES = [
	'cypress/integration/member-controller.spec.js',
	'verenigingen/tests/frontend/unit/member-form.spec.js',
	'verenigingen/tests/frontend/unit/member-lifecycle.spec.js'
];

function jsFilesUnder(dir) {
	return fs.readdirSync(dir, { withFileTypes: true }).flatMap((e) => {
		const full = path.join(dir, e.name);
		if (e.isDirectory()) return jsFilesUnder(full);
		return e.name.endsWith('.js') ? [full] : [];
	});
}

/** Repo-relative paths of every Member-bound test source (discovered + extras). */
function memberBoundFiles() {
	const discovered = jsFilesUnder(path.join(REPO_ROOT, DISCOVERY_ROOT))
		.filter((f) => !f.endsWith('test_member_mock_schema_guard.test.js'))
		.filter((f) => fs.readFileSync(f, 'utf8').includes(MEMBER_CONTROLLER_PATH))
		.map((f) => path.relative(REPO_ROOT, f));
	return [...new Set([...discovered, ...EXTRA_MEMBER_FILES])].sort();
}

module.exports = {
	REPO_ROOT,
	EXTRA_MEMBER_FILES,
	memberFieldnames,
	memberDocFieldRefs,
	phantomMemberFields,
	memberBoundFiles
};
