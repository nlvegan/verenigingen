/**
 * @fileoverview #4914: the filters skipped most figures without saying so, and one filter did nothing.
 * This drives the REAL page class on the REAL page HTML, in the DOM of jsdom. Replaced are the
 * server, the chart library and jQuery, which is not a package of this app.
 */
const fs = require('fs');
const path = require('path');

const PAGE = path.join(__dirname, '../../verenigingen/page/membership_analytics/membership_analytics');
// The desk loads this shared script on every page (app_include_js); the page uses its text helper.
const HELPERS = path.join(__dirname, '../../public/js/utils/operation-result-helpers.js');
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

	css(name, value) {
		return this.each_((element) => (element.style[name] = value));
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
			deceased_members: 0,
			left_without_date: 0,
			without_start_date: 0,
			net_growth: 1,
			growth_rate: 5,
			projected_revenue: 9
		},
		current_year_revenue: { actual_revenue: 10, estimated_remaining: 2 },
		growth_trend: [{ period: '5-11 Oct', new_members: 1, lost_members: 0, deceased_members: 0, net_growth: 1 }],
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
	let destroyed;
	let translate;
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
		destroyed = [];
		translate = (text) => text;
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
			provide() {}, // the namespace of the shared script is made below
			utils: { escape_html: escapeHtml },
			msgprint: jest.fn(),
			Chart: class {
				constructor(selector, options) {
					$(selector).html('<svg></svg>');
					charts[selector] = options;
				}

				destroy() {
					destroyed.push(this);
				}
			}
		};
		jest.spyOn(console, 'log').mockImplementation(() => {});
		const source = fs.readFileSync(`${PAGE}.js`, 'utf8');
		const helpers = fs.readFileSync(HELPERS, 'utf8');
		// The page script is plain browser JS that Frappe evaluates, so evaluating it drives the real code.
		// eslint-disable-next-line no-new-func
		const PageClass = new Function(
			'frappe',
			'$',
			'__',
			'format_currency',
			`const verenigingen = { utils: {} };\n${helpers}\n${source}\nreturn MembershipAnalytics;`
		)(
			frappe,
			$,
			(text, values = []) => translate(text).replace(/{(\d)}/g, (_match, index) => values[index]),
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

	test('the forecast shows a loss as a loss (#4956)', () => {
		const growth = (expected_growth) =>
			$(
				page.build_predictive_html({
					member_growth_forecast: {
						metrics: { current_members: 40, forecast_members: 40 + expected_growth, expected_growth }
					}
				})
			)
				.find('.metric-card')
				.last();
		expect(growth(12).find('h3').text()).toBe('+12');
		expect(growth(-12).find('h3').text()).toBe('-12');
		expect(growth(-12).find('.text-success')).toHaveLength(0);
	});

	test('the charts of the forecast are drawn when its window appears, each time (#4956)', () => {
		jest.useFakeTimers();
		const windows = [];
		const drawn = [];
		frappe.ui = {
			Dialog: class {
				constructor(options) {
					Object.assign(this, options);
					this.$wrapper = $('<div class="modal"><div class="content"></div></div>');
					this.fields_dict = { content: { $wrapper: this.$wrapper.find('.content') } };
					windows.push(this);
				}

				show() {}
			}
		};
		frappe.Chart = class {
			constructor(parent, options) {
				drawn.push([typeof parent === 'string' ? document.querySelector(parent) : parent, options.type]);
			}
		};
		// Frappe puts a window in the page after its animation, and leaves it there when it is closed.
		const appear = (dialog) => {
			$('body').append(dialog.$wrapper);
			dialog.on_page_show();
		};
		const chart_places = (dialog) =>
			['member-forecast', 'revenue-forecast', 'scenarios'].map(
				(name) => dialog.$wrapper.find(`#${name}-chart`).toArray()[0]
			);
		const projections = { year_1: { members: 3, revenue: 1 }, year_3: { members: 5, revenue: 2 } };
		const data = {
			member_growth_forecast: {
				metrics: { current_members: 3, forecast_members: 4, expected_growth: 1 },
				historical_trend: { months: ['Dec 2026'], values: [3] },
				forecast: { months: ['Jan 2027'], values: [4] }
			},
			revenue_forecast: {
				annual_projection: 9,
				monthly_forecast: [{ month: 'Jan 2027', revenue: 9 }],
				cumulative_revenue: [9]
			},
			growth_scenarios: { scenarios: { moderate: { name: 'Moderate', growth_rate: 5, projections } } }
		};
		for (const time of [0, 1]) {
			drawn.length = 0;
			page.render_predictive_dialog(data);
			jest.advanceTimersByTime(5000);
			expect(drawn).toEqual([]);
			appear(windows[time]);
			const [members, revenue, scenarios] = chart_places(windows[time]);
			expect(drawn.map(([, type]) => type)).toEqual(['bar', 'line', 'bar']);
			[members, revenue, scenarios].forEach((place, index) => expect(drawn[index][0]).toBe(place));
		}

		// Without enough data there is no place for a chart, and nothing is drawn.
		drawn.length = 0;
		page.render_predictive_dialog({
			member_growth_forecast: { error: 'Too little data' },
			revenue_forecast: { error: 'Too little data' }
		});
		appear(windows[2]);
		expect(drawn).toEqual([]);
		jest.useRealTimers();
	});

	test('the members do not seem to drop to 0 where the forecast begins (#4956)', () => {
		// The chart library draws a missing value as 0: a line falls to it, a stacked bar has no height.
		page.render_forecast_chart('#member-forecast-chart', {
			historical_trend: { months: ['Nov 2026', 'Dec 2026'], values: [2, 3] },
			forecast: { months: ['Jan 2027'], values: [4] }
		});
		const { type, barOptions, data } = charts['#member-forecast-chart'];
		expect([type, barOptions]).toEqual(['bar', { stacked: 1 }]);
		const bar_heights = data.labels.map((_, month) =>
			data.datasets.reduce((sum, { values }) => sum + values[month], 0)
		);
		expect(bar_heights).toEqual([2, 3, 4]);
	});

	test('a forecast or scenarios that are not possible are a sentence, with what they are worth above (#4960)', () => {
		const sentence = (part) => `There is no ${part} <b>and</b> no number`;
		const shown = $(
			page.build_predictive_html({
				member_growth_forecast: { error: sentence('forecast') },
				revenue_forecast: { error: sentence('revenue') },
				growth_scenarios: { error: sentence('scenario'), current_state: { members: 12, growth_rate: null } }
			})
		);
		const alerts = shown.find('.alert-warning').toArray();
		expect(alerts.map((element) => element.textContent.trim())).toEqual(
			['forecast', 'revenue', 'scenario'].map(sentence)
		);
		expect(shown.find('#scenarios-chart')).toHaveLength(0);
		expect(shown.text()).not.toMatch(/null|NaN|undefined/);
		expect(shown.find('.method-note').text()).toContain('not for a target or a budget');
		expect(shown.find('.method-note').text()).toContain('assumed seasons, not measured ones');
	});

	test('goals, cohorts, forecasts and errors are shown as they are written', () => {
		const goal = {
			name: ODD_NAME,
			goal_name: ODD_NAME,
			goal_type: 'Member Count Growth',
			achievement_percentage: 50,
			current_value: 1,
			target_value: 2
		};
		page.render_dashboard(
			dashboard({
				goals: [goal],
				cohort_analysis: [{ cohort: ODD_NAME, initial: 3, retention: [{ month: 0, rate: 100, count: 3 }] }]
			})
		);
		expect($('#goals-progress strong').text()).toBe(ODD_NAME);
		const names = $('#goals-progress [data-goal-name]').toArray();
		expect(names.map((element) => element.dataset.goalName)).toEqual([ODD_NAME, ODD_NAME, ODD_NAME]);
		expect($('#cohort-heatmap tbody strong').text()).toBe(ODD_NAME);

		const error = { error: ODD_NAME };
		const errors = $(page.build_predictive_html({ member_growth_forecast: error, revenue_forecast: error }));
		const alerts = errors.find('.alert-warning').toArray();
		expect(alerts.map((element) => element.textContent.includes(ODD_NAME))).toEqual([true, true]);

		const projections = { year_1: { members: 1, revenue: 1 }, year_3: { members: 1 } };
		const scenarios = { one: { name: ODD_NAME, description: ODD_NAME, growth_rate: 1, projections } };
		const card = $(page.build_scenarios_html({ scenarios }));
		expect(card.find('h5').text()).toBe(ODD_NAME);
		expect(card.find('p').text()).toBe(ODD_NAME);
		page.render_scenarios_chart('#scenarios-chart', { scenarios });
		expect(charts['#scenarios-chart'].data.labels).toEqual(['Noord & "Oost" ‹Jong›']);

		const cells = $(
			page.build_risk_members_html([
				{ member_name: 'x', risk_score: 0.9, risk_factors: [ODD_NAME, 'y'], recommended_action: ODD_NAME }
			])
		)
			.find('tbody td')
			.toArray();
		expect(cells[2].textContent).toBe(`${ODD_NAME}, y`);
		expect(cells[3].textContent).toBe(ODD_NAME);

		const advice = $(
			page.build_recommendations_html([
				{ recommendation: ODD_NAME, priority: ODD_NAME, impact: ODD_NAME, actions: [ODD_NAME] }
			])
		);
		['h5', 'span', 'p', 'li'].forEach((part) => expect(advice.find(part).text()).toBe(ODD_NAME));
		expect(advice.find('span').toArray()[0].getAttribute('class')).toContain(ODD_NAME.toLowerCase());
	});

	test('the details of an error in the revenue are shown as they are written', () => {
		page.render_dashboard(dashboard({ current_year_revenue: { error: ODD_NAME } }));
		$('#current-year-revenue').parent().trigger('click');
		const { message } = frappe.msgprint.mock.calls[0][0];
		expect($('<div>').html(message).text()).toContain(ODD_NAME);
	});

	test('after a failed refresh the page says that the figures are of an earlier choice', () => {
		const shown = () => $('#old-figures').toArray()[0].style.display !== 'none';
		const answer = (response) => {
			page.refresh_dashboard();
			const { callback, always } = refreshes().pop();
			if (response?.message) {
				callback(response);
			}
			always(response);
		};
		expect(shown()).toBe(false);
		answer({ message: dashboard() });
		expect(shown()).toBe(false);
		// Not every failed request calls "error"; "always" is called for each.
		answer({ exc_type: 'QueryTimeoutError' });
		expect(shown()).toBe(true);
		answer({ message: dashboard() });
		expect(shown()).toBe(false);
		answer(null);
		expect(shown()).toBe(true);
		expect(frappe.dom.unfreeze).toHaveBeenCalledTimes(frappe.dom.freeze.mock.calls.length);
	});

	test('a new choice removes the chart of the previous one', () => {
		page.render_dashboard(dashboard());
		const drawn = Object.keys(page.charts);
		expect(drawn).toHaveLength(6);
		const [growth] = [page.charts['growth-trend-chart']];
		page.render_dashboard(dashboard({ growth_trend: [] }));
		expect(destroyed).toHaveLength(6);
		expect(destroyed).toContain(growth);
		expect(page.charts).not.toHaveProperty('growth-trend-chart');
		page.render_dashboard(dashboard());
		expect(destroyed).toHaveLength(11);
	});

	test('the growth trend has bars for who came, who left and who died, and a line for the net growth', () => {
		page.render_dashboard(
			dashboard({
				growth_trend: [
					{ period: 'May', new_members: 5, lost_members: 7, deceased_members: 3, net_growth: -2 },
					{ period: 'June', new_members: 1, lost_members: 10, deceased_members: 5, net_growth: -9 }
				]
			})
		);
		expect(charts['#growth-trend-chart'].axisOptions).toMatchObject({ yAxisMax: 6, yAxisMin: -11 });
		expect(charts['#growth-trend-chart'].colors).toHaveLength(4);
		const { datasets } = charts['#growth-trend-chart'].data;
		expect(datasets.map((set) => [set.name, set.chartType, set.values])).toEqual([
			['New Members', 'bar', [5, 1]],
			['Members Who Left', 'bar', [-4, -5]],
			['Deceased', 'bar', [-3, -5]],
			['Net Growth', 'line', [-2, -9]]
		]);
	});

	test('the card for net growth shows who came, who left and who died (#4938)', () => {
		const summary = { ...dashboard().summary, new_members: 5, lost_members: 7, deceased_members: 3 };
		page.render_dashboard(dashboard({ summary }));
		expect($('#net-growth-parts').text()).toBe('5 new, 4 left, 3 died');
	});

	test('the page says how many people left without a known date, and only then (#4938)', () => {
		const note = () => $('#left-without-date').toArray()[0];
		page.render_dashboard(dashboard({ summary: { ...dashboard().summary, left_without_date: 2 } }));
		expect(note().style.display).not.toBe('none');
		expect(note().textContent).toContain('2 people left');
		page.render_dashboard(dashboard({ summary: { ...dashboard().summary, left_without_date: 0 } }));
		expect(note().style.display).toBe('none');
	});

	test('a part whose members do not add up to the card says why, on its own card (#4969)', () => {
		const parts = {
			by_chapter: '#chapter-segmentation-chart',
			chapter_growth_over_time: '#region-segmentation-chart',
			volunteer_participation_by_chapter: '#volunteer-participation-chart',
			membership_breakdown: '#membership-breakdown'
		};
		const { segmentation } = dashboard();
		const shown = () =>
			$('.part-note')
				.toArray()
				.filter((element) => element.style.display !== 'none');
		Object.entries(parts).forEach(([part, chart]) => {
			const notes = { [part]: '2 more <b>than</b> the card' };
			page.render_dashboard(dashboard({ segmentation: { ...segmentation, notes } }));
			expect(shown().map((element) => element.textContent)).toEqual([notes[part]]);
			expect($(shown()[0]).closest('.card').find(chart)).toHaveLength(1);
		});
		page.render_dashboard(dashboard({ segmentation: { ...segmentation, notes: {} } }));
		expect(shown()).toHaveLength(0);
	});

	test('chapters that do not fit in the chart are one bar together (#4969)', () => {
		const { segmentation } = dashboard();
		const labels = () => charts['#chapter-segmentation-chart'].data.labels;
		const values = () => charts['#chapter-segmentation-chart'].data.datasets[0].values;
		const chapters = (number) =>
			Array.from({ length: number }, (_, index) => ({ name: `C${index}`, total_members: 20 - index }));
		page.render_dashboard(dashboard({ segmentation: { ...segmentation, by_chapter: chapters(10) } }));
		expect(labels()).toHaveLength(10);
		expect(labels()).not.toContain('Other chapters');
		page.render_dashboard(dashboard({ segmentation: { ...segmentation, by_chapter: chapters(12) } }));
		expect(labels().slice(9)).toEqual(['C9', 'Other chapters']);
		expect(values().slice(9)).toEqual([11, 10 + 9]);
	});

	test('members without a type have no amount, and an amount of 0 is still shown (#4969)', () => {
		const breakdown = (revenue) => {
			const membership_breakdown = [{ membership_type: 'No Membership Type', count: 2, revenue }];
			page.render_dashboard(dashboard({ membership_breakdown }));
			return $('#membership-breakdown').text();
		};
		expect(breakdown(null)).toContain('2 members');
		expect(breakdown(null)).not.toContain('€');
		expect(breakdown(0)).toContain('€ 0');
	});

	test('the page translates its own groups, not the name of a chapter (#4969)', () => {
		translate = (text) => `nl:${text}`;
		const { segmentation } = dashboard();
		const by_chapter = [
			{ name: 'No Chapter', total_members: 2 },
			{ name: 'Utrecht', total_members: 1 }
		];
		const by_age = [{ name: 'Unknown', total_members: 3 }];
		page.render_dashboard(dashboard({ segmentation: { ...segmentation, by_chapter, by_age } }));
		expect(charts['#chapter-segmentation-chart'].data.labels).toEqual(['nl:No Chapter', 'Utrecht']);
		expect(charts['#age-segmentation-chart'].data.labels).toEqual(['nl:Unknown']);
	});

	test('the page says how many members have no start date, and only then (#4969)', () => {
		const note = () => $('#without-start-date').toArray()[0];
		page.render_dashboard(dashboard({ summary: { ...dashboard().summary, without_start_date: 2 } }));
		expect(note().style.display).not.toBe('none');
		expect(note().textContent).toContain('(Member Since): 2.');
		page.render_dashboard(dashboard({ summary: { ...dashboard().summary, without_start_date: 0 } }));
		expect(note().style.display).toBe('none');
	});

	test('with an age group the page says that an unknown age is in none (#4969)', () => {
		page.render_dashboard(dashboard());
		expect(visible('age')).toEqual([false]);
		page.filters.age_group = '65+';
		page.render_dashboard(dashboard());
		expect(visible('age')).toEqual([true]);
	});

	test('a chapter that became empty has a line down to 0 (#4938)', () => {
		const time_series = {
			A: [
				{ date: '2026-10-31', member_count: 2 },
				{ date: '2026-12-25', member_count: 0 }
			],
			B: [{ date: '2026-12-25', member_count: 1 }]
		};
		const { segmentation } = dashboard();
		segmentation.chapter_growth_over_time = { chapters: ['A', 'B'], time_series };
		page.render_dashboard(dashboard({ segmentation }));
		const { datasets } = charts['#region-segmentation-chart'].data;
		expect(datasets.map((set) => [set.name, set.values])).toEqual([
			['B', [null, 1]],
			['A', [2, 0]]
		]);
	});
});
