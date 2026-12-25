/**
 * @fileoverview #4914: the filters skipped most figures without saying so, and one filter did nothing.
 * This drives the REAL page class on the REAL page HTML, in the DOM of jsdom. Replaced are the
 * server, the chart library and jQuery, which is not a package of this app.
 */
const fs = require('fs');
const path = require('path');

const PAGE = path.join(__dirname, '../../verenigingen/page/membership_analytics/membership_analytics');
const ODD_NAME = 'Noord & "Oost" <Jong>';

const escapeHtml = (text) =>
	String(text).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

/** The few jQuery functions that the page and these tests use, on the real DOM. */
class Elements {
	constructor(what) {
		if (typeof what === 'string' && what.trim().startsWith('<')) {
			const holder = document.createElement('div');
			holder.innerHTML = what;
			this.elements = [...holder.children];
		} else if (typeof what === 'string') {
			const [, base, contains] = what.match(/^(.*?)(?::contains\("(.*)"\))?$/);
			this.elements = [...document.querySelectorAll(base)].filter(
				(element) => !contains || element.textContent.includes(contains)
			);
		} else {
			this.elements = [].concat(what);
		}
	}

	get length() {
		return this.elements.length;
	}

	toArray() {
		return this.elements;
	}

	each_(action) {
		this.elements.forEach(action);
		return this;
	}

	property_(name, value) {
		return value === undefined
			? this.elements.map((element) => element[name]).join('')
			: this.each_((element) => (element[name] = value));
	}

	text(value) {
		return this.property_('textContent', value);
	}

	html(value) {
		return this.property_('innerHTML', value);
	}

	val(value) {
		return this.property_('value', value);
	}

	empty() {
		return this.html('');
	}

	append(content) {
		const nodes = (content instanceof Elements ? content : new Elements(content)).elements;
		return this.each_((element) => element.append(...nodes));
	}

	on(event, action) {
		return this.each_((element) => element.addEventListener(event, action));
	}

	trigger(event) {
		return this.each_((element) => element.dispatchEvent(new window.Event(event)));
	}

	toggle(shown) {
		return this.each_((element) => (element.style.display = shown ? '' : 'none'));
	}

	first() {
		return new Elements(this.elements.slice(0, 1));
	}

	last() {
		return new Elements(this.elements.slice(-1));
	}

	parent() {
		return new Elements(this.elements.map((element) => element.parentElement));
	}

	closest(selector) {
		return new Elements(this.elements.map((element) => element.closest(selector)).filter(Boolean));
	}

	find(selector) {
		return new Elements(this.elements.flatMap((element) => [...element.querySelectorAll(selector)]));
	}
}

function dashboard(overrides = {}) {
	return {
		summary: {
			total_members: 3,
			new_members: 1,
			lost_members: 0,
			net_growth: 1,
			growth_rate: 5,
			projected_revenue: 9
		},
		current_year_revenue: { actual_revenue: 10, estimated_remaining: 2 },
		growth_trend: [{ period: '5-11 Oct', new_members: 1, lost_members: 0, net_growth: 1 }],
		revenue_projection: [{ membership_type: ODD_NAME, revenue: 10 }],
		goals: [],
		membership_breakdown: [{ membership_type: ODD_NAME, count: 1, revenue: 10 }],
		insights: [{ type: 'success', message: `Chapter ${ODD_NAME} growing 20% faster than average` }],
		segmentation: {
			by_chapter: [{ name: ODD_NAME, total_members: 3 }],
			chapter_growth_over_time: {
				chapters: [ODD_NAME],
				time_series: { [ODD_NAME]: [{ date: '2026-12-25', member_count: 3 }] }
			},
			by_age: [{ name: '36-40', total_members: 3 }],
			volunteer_participation_by_chapter: [{ chapter: ODD_NAME, volunteers: 1, non_volunteers: 2 }]
		},
		cohort_analysis: [{ cohort: 'Dec 2026', initial: 3, retention: [{ month: 0, rate: 100, count: 3 }] }],
		last_updated: '2026-12-25 12:00:00',
		...overrides
	};
}

describe('Membership Analytics figures and filters (#4914)', () => {
	let frappe;
	let page;
	let charts;
	let calls;
	let $;

	const refreshes = () => calls.filter((call) => call.method.endsWith('get_dashboard_data'));
	const visible = (note) =>
		$(`.filter-note[data-note="${note}"]`)
			.toArray()
			.map((element) => element.style.display !== 'none');

	beforeEach(() => {
		const html = fs.readFileSync(`${PAGE}.html`, 'utf8').replace(/{{ __\("(.*?)"\) }}/g, '$1');
		document.body.innerHTML = html;
		$ = (what) => new Elements(what);
		calls = [];
		charts = {};
		frappe = {
			pages: { 'membership-analytics': {} },
			call: (options) => {
				calls.push(options);
				const names = { Chapter: [{ name: ODD_NAME }], 'Membership Type': [{ name: ODD_NAME }] };
				if (options.args.doctype) {
					options.callback({ message: names[options.args.doctype] });
				}
			},
			dom: { freeze: jest.fn(), unfreeze: jest.fn() },
			datetime: { str_to_user: (text) => text },
			defaults: { get_default: () => 'EUR' },
			utils: { escape_html: escapeHtml },
			Chart: class {
				constructor(selector, options) {
					$(selector).html('<svg></svg>');
					charts[selector] = options;
				}

				destroy() {}
			}
		};
		jest.spyOn(console, 'log').mockImplementation(() => {});
		const source = fs.readFileSync(`${PAGE}.js`, 'utf8');
		// The page script is plain browser JS that Frappe evaluates, so evaluating it drives the real code.
		// eslint-disable-next-line no-new-func
		const PageClass = new Function(
			'frappe',
			'$',
			'__',
			'format_currency',
			`${source}\nreturn MembershipAnalytics;`
		)(
			frappe,
			$,
			(text) => text,
			(amount) => `€ ${amount}`
		);
		page = new PageClass({});
		page.setup_filters();
	});

	afterEach(() => {
		jest.restoreAllMocks();
		document.body.innerHTML = '';
	});

	test('the filter on the payment method, which did nothing, is gone', () => {
		expect($('#filter-payment-method')).toHaveLength(0);
		expect(page.filters).not.toHaveProperty('payment_method');
		const filters = $('#advanced-filters select').toArray();
		expect(filters.map((element) => element.id)).toEqual([
			'filter-chapter',
			'filter-region',
			'filter-membership-type',
			'filter-age-group'
		]);
	});

	test.each([
		['chapter', '#filter-chapter'],
		['membership_type', '#filter-membership-type']
	])('a %s with any name can be chosen and reaches the server as it is written', (name, selector) => {
		const option = $(`${selector} option`).last();
		expect(option.text()).toBe(ODD_NAME);
		$(selector).val(ODD_NAME).trigger('change');
		expect(refreshes()).toHaveLength(1);
		expect(refreshes()[0].args.filters[name]).toBe(ODD_NAME);
	});

	test('reset clears the filters and loads the page once', () => {
		$('#filter-region').val('Utrecht').trigger('change');
		calls.length = 0;
		$('#btn-reset-filters').trigger('click');
		expect(refreshes()).toHaveLength(1);
		expect(refreshes()[0].args.filters).toMatchObject({
			chapter: null,
			region: null,
			membership_type: null,
			age_group: null
		});
	});

	test('names are shown as they are written', () => {
		page.render_dashboard(dashboard());
		expect($('#membership-breakdown strong').text()).toBe(ODD_NAME);
		expect($('#insights-list').text()).toContain(ODD_NAME);
		const html = page.build_risk_members_html([
			{ member_name: ODD_NAME, risk_score: 0.9, risk_factors: ['x'], recommended_action: 'y' }
		]);
		expect($(html).find('tbody td').first().text()).toBe(ODD_NAME);
	});

	test('names in a chart are the same in the axis and in the tooltip', () => {
		page.render_dashboard(dashboard());
		const names = [
			charts['#revenue-chart'].data.labels[0],
			charts['#chapter-segmentation-chart'].data.labels[0],
			charts['#volunteer-participation-chart'].data.labels[0],
			charts['#region-segmentation-chart'].data.datasets[0].name
		];
		names.forEach((name) => {
			expect(name).toBe('Noord & "Oost" ‹Jong›');
			expect($('<div>').html(name).text()).toBe(name);
		});
		expect(charts['#age-segmentation-chart'].data.labels).toEqual(['36-40']);
	});

	test.each([
		['chapter', 'Utrecht'],
		['region', 'Utrecht'],
		['membership_type', 'Lid'],
		['age_group', '65+']
	])('with a filter on %s the goals say that it does not apply to them', (name, value) => {
		page.render_dashboard(dashboard());
		expect(visible('members')).toEqual([false]);
		page.filters[name] = value;
		page.render_dashboard(dashboard());
		expect(visible('members')).toEqual([true]);
		expect($('.filter-note[data-note="members"]').closest('.card').find('#goals-progress')).toHaveLength(1);
		page.filters[name] = null;
		page.render_dashboard(dashboard());
		expect(visible('members')).toEqual([false]);
	});

	test('with a Quarter or a Month every figure of the whole year says so', () => {
		page.render_dashboard(dashboard());
		expect(visible('period')).not.toContain(true);
		['quarter', 'month'].forEach((period) => {
			page.filters.period = period;
			page.render_dashboard(dashboard());
			expect(visible('period')).not.toContain(false);
		});
		const partsWithNote = [
			'#total-members',
			'#current-year-revenue',
			'#revenue-chart',
			'#goals-progress',
			'#membership-breakdown',
			'#insights-list'
		];
		partsWithNote.forEach((part) => {
			expect($(part).closest('.card').find('.filter-note[data-note="period"]')).toHaveLength(1);
		});
		['#net-growth', '#growth-rate', '#growth-trend-chart'].forEach((part) => {
			expect($(part).closest('.card').find('.filter-note[data-note="period"]')).toHaveLength(0);
		});
		expect($('h4:contains("Member Segmentation")').parent().find('.filter-note[data-note="period"]')).toHaveLength(
			1
		);
		expect($('#cohort-heatmap').closest('.card').text()).toContain('All years');
	});

	test('a figure without data shows that, and not the figures of the last choice', () => {
		page.render_dashboard(dashboard());
		expect($('#cohort-heatmap table')).toHaveLength(1);
		page.render_dashboard(
			dashboard({
				segmentation: {
					by_chapter: [],
					chapter_growth_over_time: { chapters: [], time_series: {} },
					by_age: [],
					volunteer_participation_by_chapter: []
				},
				cohort_analysis: [],
				membership_breakdown: [],
				insights: []
			})
		);
		[
			'#cohort-heatmap',
			'#chapter-segmentation-chart',
			'#region-segmentation-chart',
			'#age-segmentation-chart',
			'#volunteer-participation-chart'
		].forEach((selector) => {
			expect($(`${selector} table, ${selector} svg`)).toHaveLength(0);
			expect($(selector).text()).toContain('No ');
		});
	});

	test('the forecasts say that the filters do not apply to them', () => {
		expect(page.build_predictive_html({})).not.toContain('do not apply');
		page.filters.chapter = 'Utrecht';
		expect(page.build_predictive_html({})).toContain('do not apply');
	});
});
