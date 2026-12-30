/**
 * @fileoverview Membership Analytics Dashboard - Advanced Business Intelligence and Predictive Analytics (Fixed v2.0)
 *
 * This module provides comprehensive analytics and business intelligence capabilities for association
 * membership management, featuring real-time dashboards, predictive modeling, cohort analysis,
 * churn prediction, revenue forecasting, and executive reporting. The system supports strategic
 * decision-making through data-driven insights and automated alert systems.
 *
 * Key Features:
 * - Real-time membership growth tracking and trend analysis
 * - Predictive analytics with 12-month forecasting models
 * - Advanced cohort retention analysis and churn prediction
 * - Revenue projection and membership value optimization
 * - Regional and demographic segmentation analytics
 * - Goal setting and progress tracking with automated alerts
 * - Executive dashboards with export capabilities
 * - Risk assessment and member engagement analytics
 *
 * Business Value:
 * - Strategic planning through data-driven member growth insights
 * - Proactive churn prevention with risk identification
 * - Revenue optimization through membership value analysis
 * - Performance monitoring against organizational goals
 * - Operational efficiency through automated reporting
 * - Compliance support with detailed analytics audit trails
 *
 * Technical Architecture:
 * - Frappe framework integration with custom page controllers
 * - Chart.js integration for interactive data visualizations
 * - Real-time data processing with 5-minute auto-refresh
 * - Advanced filtering with multi-dimensional analytics
 * - Export capabilities (Excel, CSV) for reporting
 * - Mobile-responsive dashboard design
 *
 * Security Features:
 * - Role-based access control for analytics data
 * - Audit logging for all dashboard interactions
 * - Data anonymization for sensitive member information
 * - GDPR-compliant member data handling
 *
 * Performance Optimizations:
 * - Cached analytics data with intelligent refresh
 * - Optimized database queries for large datasets
 * - Progressive data loading for enhanced user experience
 * - Memory-efficient chart rendering and updates
 *
 * @author Verenigingen Development Team
 * @version 2.1.0
 * @since 1.0.0
 *
 * @requires frappe
 * @requires frappe.Chart
 * @requires verenigingen.verenigingen.page.membership_analytics.membership_analytics (Python backend)
 * @requires verenigingen.verenigingen.page.membership_analytics.predictive_analytics (ML backend)
 *
 * @example
 * // Dashboard is automatically initialized when accessing the Membership Analytics page
 * // Access via: Workspace > Analytics > Membership Analytics Dashboard
 *
 * @see {@link /app/membership-analytics} Dashboard URL
 * @see {@link verenigingen.verenigingen.doctype.membership_analytics_snapshot} Snapshot Management
 * @see {@link verenigingen.verenigingen.report} Related Analytics Reports
 */

/**
 * Frappe page loader for Membership Analytics Dashboard
 * Initializes the analytics dashboard with proper page structure and controls
 *
 * @param {Object} wrapper - Frappe page wrapper element
 * @throws {Error} If page initialization fails or user lacks permissions
 */
frappe.pages['membership-analytics'].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __('Membership Analytics Dashboard'),
		single_column: true
	});

	// Create the page
	const membership_analytics = new MembershipAnalytics(page);
	membership_analytics.make();
};

/**
 * @class MembershipAnalytics
 * @classdesc Advanced Membership Analytics Dashboard with Predictive Intelligence
 *
 * Provides comprehensive business intelligence for association membership management,
 * featuring real-time analytics, predictive modeling, cohort analysis, and strategic
 * planning tools. Supports executive decision-making through interactive dashboards
 * and automated insights.
 *
 * Core Capabilities:
 * - Membership growth tracking and trend analysis
 * - Revenue forecasting and optimization analytics
 * - Churn prediction and retention modeling
 * - Demographic and geographic segmentation
 * - Goal setting and performance monitoring
 * - Risk assessment and early warning systems
 *
 * Analytics Features:
 * - Real-time dashboard with auto-refresh (5-minute intervals)
 * - Interactive filtering by time, region, demographics
 * - Comparative analysis (year-over-year, period comparisons)
 * - Cohort retention analysis with heatmap visualization
 * - Predictive scenarios (conservative, optimistic, aggressive growth)
 * - Export capabilities for executive reporting
 *
 * Data Sources:
 * - Member registration and lifecycle events
 * - Payment transactions and revenue data
 * - Engagement metrics and activity tracking
 * - Chapter performance and regional analytics
 * - External economic and demographic indicators
 *
 * @since 1.0.0
 * @version 2.1.0
 */
class MembershipAnalytics {
	/**
	 * @constructor
	 * @description Initializes the Membership Analytics Dashboard with default configuration
	 *
	 * Sets up the analytics environment with comprehensive filtering options,
	 * chart management, and real-time data refresh capabilities. Establishes
	 * baseline analytics parameters for member growth tracking and business intelligence.
	 *
	 * @param {Object} page - Frappe page object for dashboard rendering
	 *
	 * @property {Object} page - Main page container for dashboard UI
	 * @property {Object} charts - Chart instances management for memory optimization
	 * @property {Object} filters - Multi-dimensional filtering configuration
	 * @property {number} filters.year - Current analysis year (default: current year)
	 * @property {string} filters.period - Analysis period (year/quarter/month)
	 * @property {boolean} filters.compare_previous - Enable period comparison
	 * @property {string|null} filters.chapter - Chapter-specific filtering
	 * @property {string|null} filters.region - Geographic region filtering
	 * @property {string|null} filters.membership_type - Membership type segmentation
	 * @property {string|null} filters.age_group - Demographic age grouping
	 *
	 * @since 1.0.0
	 */
	constructor(page) {
		this.page = page;
		this.charts = {};
		this.filters = {
			year: new Date().getFullYear(),
			period: 'year',
			compare_previous: false,
			cohort_interval: 'monthly',
			chapter: null,
			region: null,
			membership_type: null,
			age_group: null
		};
	}

	/**
	 * @method make
	 * @description Initializes and renders the complete analytics dashboard
	 *
	 * Orchestrates the dashboard creation process including HTML template rendering,
	 * filter setup, button configuration, and initial data loading. Establishes
	 * auto-refresh mechanism for real-time analytics updates.
	 *
	 * Dashboard Components:
	 * - Summary cards with key performance indicators
	 * - Interactive charts for growth trends and revenue analysis
	 * - Advanced filtering interface with multi-dimensional options
	 * - Goal tracking and progress monitoring
	 * - Export and snapshot capabilities
	 * - Predictive analytics and risk assessment tools
	 *
	 * @throws {Error} If template rendering fails or backend connectivity issues
	 * @since 1.0.0
	 */
	make() {
		// Add HTML content
		$(this.page.main).html(frappe.render_template('membership_analytics', {}));

		// Initialize components
		this.setup_filters();
		this.setup_buttons();
		this.refresh_dashboard();

		// Auto-refresh every 5 minutes
		setInterval(() => this.refresh_dashboard(), 5 * 60 * 1000);
	}

	setup_filters() {
		// Populate year dropdown
		const currentYear = new Date().getFullYear();
		const yearSelect = $('#filter-year');

		for (let year = currentYear; year >= currentYear - 5; year--) {
			yearSelect.append(`<option value="${year}">${year}</option>`);
		}

		// Set current year
		yearSelect.val(currentYear);

		// Load filter options
		this.load_filter_options();

		// Bind filter changes
		$('#filter-year, #filter-period').on('change', () => {
			this.filters.year = $('#filter-year').val();
			this.filters.period = $('#filter-period').val();
			this.refresh_dashboard();
		});

		$('#compare-previous').on('change', () => {
			this.filters.compare_previous = $('#compare-previous').is(':checked');
			this.refresh_dashboard();
		});

		// Advanced filters
		$('#filter-chapter, #filter-region, #filter-membership-type, #filter-age-group').on('change', () => {
			this.filters.chapter = $('#filter-chapter').val() || null;
			this.filters.region = $('#filter-region').val() || null;
			this.filters.membership_type = $('#filter-membership-type').val() || null;
			this.filters.age_group = $('#filter-age-group').val() || null;
			this.refresh_dashboard();
		});

		// Reset filters button
		$('#btn-reset-filters').on('click', () => {
			// One change event reads all four, so the page loads once.
			$('#filter-chapter, #filter-region, #filter-membership-type, #filter-age-group')
				.val('')
				.first()
				.trigger('change');
		});

		// Cohort interval toggle buttons
		$('#cohort-monthly').on('click', () => {
			$('#cohort-monthly').addClass('active');
			$('#cohort-quarterly').removeClass('active');
			$('#cohort-yearly').removeClass('active');
			this.filters.cohort_interval = 'monthly';
			this.refresh_dashboard();
		});

		$('#cohort-quarterly').on('click', () => {
			$('#cohort-monthly').removeClass('active');
			$('#cohort-quarterly').addClass('active');
			$('#cohort-yearly').removeClass('active');
			this.filters.cohort_interval = 'quarterly';
			this.refresh_dashboard();
		});

		$('#cohort-yearly').on('click', () => {
			$('#cohort-monthly').removeClass('active');
			$('#cohort-quarterly').removeClass('active');
			$('#cohort-yearly').addClass('active');
			this.filters.cohort_interval = 'yearly';
			this.refresh_dashboard();
		});
	}

	load_filter_options() {
		// Load chapters
		frappe.call({
			method: 'frappe.client.get_list',
			args: {
				doctype: 'Chapter',
				fields: ['name'],
				filters: {},
				limit_page_length: 0
			},
			callback: (r) => {
				if (r.message) {
					const select = $('#filter-chapter');
					r.message.forEach((chapter) => {
						const name = frappe.utils.escape_html(chapter.name);
						select.append(`<option value="${name}">${name}</option>`);
					});
				}
			}
		});

		// Load membership types
		frappe.call({
			method: 'frappe.client.get_list',
			args: {
				doctype: 'Membership Type',
				fields: ['name', 'membership_type_name'],
				filters: { is_active: 1 },
				limit_page_length: 0
			},
			callback: (r) => {
				if (r.message) {
					const select = $('#filter-membership-type');
					r.message.forEach((type) => {
						const name = frappe.utils.escape_html(type.name);
						select.append(`<option value="${name}">${name}</option>`);
					});
				}
			}
		});

		// Regions are hardcoded based on postal codes
		const regions = [
			'Drenthe',
			'Flevoland',
			'Fryslân',
			'Gelderland',
			'Groningen',
			'Limburg',
			'Noord-Brabant',
			'Noord-Holland',
			'Overijssel',
			'Utrecht',
			'Zeeland',
			'Zuid-Holland',
			'Abroad',
			'Unknown postcode'
		];
		const regionSelect = $('#filter-region');
		regions.forEach((region) => {
			regionSelect.append(`<option value="${region}">${__(region)}</option>`);
		});

		// Age groups are predefined
		const ageGroups = ['Under 20', '20-24', '25-34', '35-44', '45-54', '55-64', '65+'];
		const ageSelect = $('#filter-age-group');
		ageGroups.forEach((age) => {
			ageSelect.append(`<option value="${age}">${age}</option>`);
		});
	}

	setup_buttons() {
		// Refresh button
		$('#btn-refresh').on('click', () => {
			this.refresh_dashboard();
		});

		// Add Goal button
		$('#btn-add-goal').on('click', () => {
			this.show_goal_dialog();
		});

		// Export buttons - use event delegation for dropdown items
		$(document).on('click', '#btn-export-excel', (e) => {
			e.preventDefault();
			this.export_data('excel');
		});

		$(document).on('click', '#btn-export-csv', (e) => {
			e.preventDefault();
			this.export_data('csv');
		});

		// Create Snapshot button
		$('#btn-create-snapshot').on('click', () => {
			this.create_snapshot();
		});

		// Toggle advanced filters
		$('#btn-toggle-filters').on('click', () => {
			$('#advanced-filters').slideToggle(() => {
				// Show/hide reset button based on filter visibility
				if ($('#advanced-filters').is(':visible')) {
					$('#btn-reset-filters').show();
				} else {
					$('#btn-reset-filters').hide();
				}
			});
		});

		// Predictive Analytics button
		$('#btn-predictive').on('click', () => {
			this.show_predictive_analytics();
		});

		// Alert Rules button
		$('#btn-alert-rules').on('click', () => {
			frappe.set_route('List', 'Analytics Alert Rule');
		});
	}

	/**
	 * @method refresh_dashboard
	 * @description Refreshes all dashboard data and visualizations with current filter settings
	 *
	 * Orchestrates a complete dashboard refresh by fetching updated analytics data
	 * from the backend and re-rendering all charts, summaries, and insights.
	 * Implements proper loading states and error handling for enhanced user experience.
	 *
	 * Data Refresh Process:
	 * 1. Display loading state with progress indicator
	 * 2. Fetch comprehensive analytics data with current filters
	 * 3. Update summary cards with key performance metrics
	 * 4. Re-render all interactive charts and visualizations
	 * 5. Refresh goals, insights, and recommendations
	 * 6. Update timestamp for data freshness indication
	 *
	 * Backend Integration:
	 * - Calls Python analytics engine for data processing
	 * - Applies multi-dimensional filtering (time, geography, demographics)
	 * - Retrieves predictive analytics and trend analysis
	 * - Includes comparative metrics for period-over-period analysis
	 *
	 * Error Handling:
	 * - Network connectivity issues
	 * - Backend processing errors
	 * - Data validation failures
	 * - User permission restrictions
	 *
	 * @throws {Error} If backend communication fails or data processing errors occur
	 * @since 1.0.0
	 *
	 * @example
	 * // Triggered automatically every 5 minutes
	 * setInterval(() => this.refresh_dashboard(), 5 * 60 * 1000);
	 *
	 * // Manual refresh via button click
	 * $('#btn-refresh').on('click', () => this.refresh_dashboard());
	 */
	refresh_dashboard() {
		console.log('refresh_dashboard called with filters:', this.filters);
		// Show loading state
		frappe.dom.freeze('Loading dashboard data...');

		frappe.call({
			method: 'verenigingen.verenigingen.page.membership_analytics.membership_analytics.get_dashboard_data',
			args: {
				year: this.filters.year,
				period: this.filters.period,
				compare_previous: this.filters.compare_previous,
				cohort_interval: this.filters.cohort_interval,
				filters: this.filters
			},
			callback: (r) => {
				console.log('Dashboard data received:', r.message);
				if (r.message) {
					this.render_dashboard(r.message);
				}
			},
			error: () => {
				frappe.msgprint(__('Error loading dashboard data'));
			},
			// Also after a failure that does not call "error".
			always: (r) => {
				frappe.dom.unfreeze();
				$('#old-figures').toggle(!r?.message);
			}
		});
	}

	/** Does a filter choose members? Every figure follows these filters, except the goals and the forecasts. */
	has_member_filter() {
		const { chapter, region, membership_type, age_group } = this.filters;
		return Boolean(chapter || region || membership_type || age_group);
	}

	/** The groups that the server names, not a name that someone typed in. */
	group_name(name) {
		return ['Unknown', 'No Chapter', 'No Membership Type'].includes(name) ? __(name) : name;
	}

	/** Say at each part why its members added up are not the number on the card. */
	update_part_notes(notes = {}) {
		$('.part-note')
			.toArray()
			.forEach((element) => {
				const text = notes[element.getAttribute('data-part')] || '';
				$(element).text(text).toggle(!!text);
			});
	}

	/** Say with each part which choice does not apply to it. */
	update_filter_notes() {
		$('.filter-note[data-note="age"]').toggle(!!this.filters.age_group);
		$('.filter-note[data-note="members"]').toggle(this.has_member_filter());
		$('.filter-note[data-note="period"]').toggle(this.filters.period !== 'year');
	}

	/** A name for a chart, that looks the same on the axis and in the tooltip. */
	chart_text(text) {
		return String(text).replace(/</g, '‹').replace(/>/g, '›');
	}

	/** Draw a chart in place of the previous one, or say that there is no data. */
	draw_chart(element_id, options) {
		if (this.charts[element_id]) {
			this.charts[element_id].destroy();
			delete this.charts[element_id];
		}
		if (!options.data.labels.length) {
			$(`#${element_id}`).html(`<p class="text-muted">${__('No data for this choice')}</p>`);
			return;
		}
		this.charts[element_id] = new frappe.Chart(`#${element_id}`, options);
	}

	render_dashboard(data) {
		this.update_filter_notes();

		// Update summary cards
		this.update_summary_cards(data.summary, data.previous_period, data.current_year_revenue);

		// Update charts
		this.render_growth_chart(data.growth_trend);
		this.render_revenue_chart(data.revenue_projection);

		// Update goals and breakdown
		this.render_goals_progress(data.goals);
		this.render_membership_breakdown(data.membership_breakdown);

		// Update insights
		this.render_insights(data.insights);

		// Render segmentation data
		if (data.segmentation) {
			console.log('Segmentation data:', data.segmentation);
			this.render_segmentation(data.segmentation);
			this.update_part_notes(data.segmentation.notes);
		}

		// Render cohort analysis
		if (data.cohort_analysis) {
			this.render_cohort_analysis(data.cohort_analysis);
		}

		// Update last updated time
		$('#last-updated').text(frappe.datetime.str_to_user(data.last_updated));
	}

	update_summary_cards(summary, previous, current_year_revenue) {
		console.log('Updating summary cards. Previous period data:', previous);

		// Total Members
		$('#total-members').text(this.format_number(summary.total_members));

		// Show total members change if previous data available
		if (previous) {
			const member_change = summary.total_members - previous.total_members;
			const member_change_pct = previous.total_members
				? ((member_change / previous.total_members) * 100).toFixed(1)
				: 0;
			$('#total-members-change').html(
				`<i class="fa fa-${member_change >= 0 ? 'arrow-up' : 'arrow-down'}"></i> ${member_change_pct}% vs previous period`
			);
		} else {
			$('#total-members-change').html('');
		}

		// Net Growth
		$('#net-growth').html(this.format_growth_number(summary.net_growth));
		$('#net-growth-parts').text(
			__('{0} new, {1} left, {2} died', [
				summary.new_members,
				summary.lost_members - summary.deceased_members,
				summary.deceased_members
			])
		);
		$('#left-without-date')
			.text(
				__(
					'{0} people left, but the date is not known. They are missing from past years, from who left, and from the cohorts. For those with the status Quit, an administrator can use the report Member End Date Reconstruction to find the dates.',
					[summary.left_without_date]
				)
			)
			.toggle(summary.left_without_date > 0);
		$('#without-start-date')
			.text(
				__('Members without a start date (Member Since): {0}. They are not counted on this page.', [
					summary.without_start_date
				])
			)
			.toggle(summary.without_start_date > 0);

		// Growth Rate
		$('#growth-rate').text(`${summary.growth_rate.toFixed(1)}%`);

		// Current Year Revenue
		if (current_year_revenue) {
			if (current_year_revenue.error) {
				$('#current-year-revenue').html('<span class="text-danger">Error</span>');
				$('#current-year-estimated').html(`<span class="text-muted small">${__('Click for details')}</span>`);
				$('#current-year-revenue')
					.parent()
					.css('cursor', 'pointer')
					.on('click', () => {
						frappe.msgprint({
							title: __('Revenue Calculation Error'),
							message: __('Error loading current year revenue: {0}', [
								frappe.utils.escape_html(current_year_revenue.error)
							]),
							indicator: 'red'
						});
					});
			} else {
				$('#current-year-revenue').text(this.format_currency(current_year_revenue.actual_revenue));
				$('#current-year-estimated').html(
					`(+ ${this.format_currency(current_year_revenue.estimated_remaining)} ${__('for uncovered periods')})`
				);
			}
		}

		// Projected Revenue
		$('#projected-revenue').text(this.format_currency(summary.projected_revenue));
		// Update the label to show the actual projection year
		const projection_year = parseInt(this.filters.year, 10) + 1;
		$('#projected-revenue-label').text(projection_year);

		// Show comparison if available
		if (previous) {
			// Net Growth comparison
			const growth_change = summary.net_growth - previous.net_growth;
			const growth_pct = previous.net_growth
				? ((growth_change / Math.abs(previous.net_growth)) * 100).toFixed(1)
				: 0;

			$('#net-growth-change').html(
				`<i class="fa fa-${growth_change >= 0 ? 'arrow-up' : 'arrow-down'}"></i> ${growth_pct}% vs previous`
			);

			// Growth Rate comparison (percentage point change)
			const rate_change = summary.growth_rate - previous.growth_rate;
			const rate_color = rate_change >= 0 ? 'success' : 'danger';
			$('#growth-rate').html(
				`${summary.growth_rate.toFixed(1)}% <small class="text-${rate_color}"><i class="fa fa-${rate_change >= 0 ? 'arrow-up' : 'arrow-down'}"></i> ${Math.abs(rate_change).toFixed(1)}pp</small>`
			);
		} else {
			// Clear comparison displays when not comparing
			$('#net-growth-change').html('');
			$('#growth-rate').html(`${summary.growth_rate.toFixed(1)}%`);
		}
	}

	render_growth_chart(data) {
		const chart_data = {
			labels: data.map((d) => d.period),
			datasets: [
				{
					name: __('New Members'),
					values: data.map((d) => d.new_members),
					chartType: 'bar'
				},
				{
					name: __('Members Who Left'),
					values: data.map((d) => d.deceased_members - d.lost_members),
					chartType: 'bar'
				},
				{
					name: __('Deceased'),
					values: data.map((d) => -d.deceased_members),
					chartType: 'bar'
				},
				{
					name: __('Net Growth'),
					values: data.map((d) => d.net_growth),
					chartType: 'line'
				}
			]
		};

		// Calculate dynamic y-axis max (20% above highest value)
		const maxValue = Math.max(...data.map((d) => d.new_members), ...data.map((d) => d.net_growth));
		const minValue = Math.min(...chart_data.datasets.flatMap((set) => set.values), 0);
		const yMax = Math.ceil(maxValue * 1.2);
		const yMin = Math.floor(minValue * 1.2);

		this.draw_chart('growth-trend-chart', {
			data: chart_data,
			type: 'axis-mixed',
			height: 300,
			colors: ['#5e64ff', '#ff4757', '#6c757d', '#2ecc71'],
			axisOptions: {
				xAxisMode: 'tick',
				xIsSeries: true,
				yAxisMax: yMax,
				yAxisMin: yMin
			},
			barOptions: {
				stacked: false
			}
		});
	}

	render_revenue_chart(data) {
		const chart_data = {
			labels: data.map((d) => this.chart_text(d.membership_type)),
			datasets: [
				{
					name: __('Revenue'),
					values: data.map((d) => d.revenue)
				}
			]
		};

		// Calculate dynamic y-axis max (20% above highest value)
		const maxValue = Math.max(...data.map((d) => d.revenue));
		const yMax = Math.ceil(maxValue * 1.2);

		this.draw_chart('revenue-chart', {
			data: chart_data,
			type: 'bar',
			height: 300,
			colors: ['#00d2d3'],
			axisOptions: {
				yAxisMax: yMax
			},
			format_tooltip_y: (d) => this.format_currency(d)
		});
	}

	render_goals_progress(goals) {
		const container = $('#goals-progress');
		container.empty();

		if (!goals || goals.length === 0) {
			container.html(`<p class="text-muted">${__('No goals set for this period')}</p>`);
			return;
		}

		goals.forEach((goal) => {
			const progress_class =
				goal.achievement_percentage >= 100
					? 'progress-bar-success'
					: goal.achievement_percentage >= 75
						? 'progress-bar-warning'
						: 'progress-bar-danger';

			const goal_id = frappe.utils.escape_html(goal.name);
			const goal_html = `
                <div class="goal-item mb-3" data-goal-name="${goal_id}">
                    <div class="d-flex justify-content-between mb-1">
                        <strong>${frappe.utils.escape_html(goal.goal_name)}</strong>
                        <div>
                            <span class="mr-2">${goal.achievement_percentage.toFixed(1)}%</span>
                            <a href="#" class="btn-edit-goal text-muted" data-goal-name="${goal_id}" title="${__('Edit Goal')}">
                                <i class="fa fa-pencil"></i>
                            </a>
                            <a href="#" class="btn-delete-goal text-muted ml-1" data-goal-name="${goal_id}" title="${__('Delete Goal')}">
                                <i class="fa fa-trash"></i>
                            </a>
                        </div>
                    </div>
                    <div class="progress">
                        <div class="progress-bar ${progress_class}"
                             style="width: ${Math.min(goal.achievement_percentage, 100)}%">
                        </div>
                    </div>
                    <small class="text-muted">
                        ${this.format_goal_value(goal.current_value, goal.goal_type)} /
                        ${this.format_goal_value(goal.target_value, goal.goal_type)}
                    </small>
                </div>
            `;
			container.append(goal_html);
		});

		// Attach event handlers for edit/delete buttons
		$('.btn-edit-goal').on('click', (e) => {
			e.preventDefault();
			const goal_name = $(e.currentTarget).data('goal-name');
			this.edit_goal(goal_name);
		});

		$('.btn-delete-goal').on('click', (e) => {
			e.preventDefault();
			const goal_name = $(e.currentTarget).data('goal-name');
			this.delete_goal(goal_name);
		});
	}

	render_membership_breakdown(data) {
		const container = $('#membership-breakdown');
		container.empty();

		if (!data || data.length === 0) {
			container.html(`<p class="text-muted">${__('No membership data available')}</p>`);
			return;
		}

		const total = data.reduce((sum, item) => sum + item.count, 0);

		data.forEach((item) => {
			const percentage = ((item.count / total) * 100).toFixed(1);
			const breakdown_html = `
                <div class="breakdown-item mb-3">
                    <div class="d-flex justify-content-between">
                        <strong>${frappe.utils.escape_html(this.group_name(item.membership_type))}</strong>
                        <span>${item.count} members</span>
                    </div>
                    <div class="progress" style="height: 10px;">
                        <div class="progress-bar" style="width: ${percentage}%"></div>
                    </div>
                    <small class="text-muted">${item.revenue === null ? '' : this.format_currency(item.revenue)}</small>
                </div>
            `;
			container.append(breakdown_html);
		});
	}

	render_insights(insights) {
		const container = $('#insights-list');
		container.empty();

		if (!insights || insights.length === 0) {
			container.html(`<p class="text-muted">${__('No insights available')}</p>`);
			return;
		}

		insights.forEach((insight) => {
			const insight_html = `
                <div class="insight-item insight-${insight.type}">
                    <i class="fa fa-${this.get_insight_icon(insight.type)}"></i>
                    ${frappe.utils.escape_html(insight.message)}
                </div>
            `;
			container.append(insight_html);
		});
	}

	show_goal_dialog() {
		const d = new frappe.ui.Dialog({
			title: __('Add Membership Goal'),
			fields: [
				{
					label: __('Goal Name'),
					fieldname: 'goal_name',
					fieldtype: 'Data',
					reqd: 1
				},
				{
					label: __('Goal Type'),
					fieldname: 'goal_type',
					fieldtype: 'Select',
					options: [
						'Member Count Growth',
						'Revenue Growth',
						'Retention Rate',
						'New Member Acquisition',
						'Churn Reduction',
						'Chapter Expansion'
					],
					reqd: 1,
					onchange: () => {
						const goal_type = d.get_value('goal_type');
						this.update_target_field_label(d, goal_type);
					}
				},
				{
					label: __('Target Value'),
					fieldname: 'target_value',
					fieldtype: 'Float',
					reqd: 1,
					description: __('Enter number or percentage based on goal type')
				},
				{
					label: __('Goal Year'),
					fieldname: 'goal_year',
					fieldtype: 'Int',
					default: new Date().getFullYear(),
					reqd: 1
				},
				{
					label: __('Start Date'),
					fieldname: 'start_date',
					fieldtype: 'Date',
					default: frappe.datetime.year_start(),
					reqd: 1
				},
				{
					label: __('End Date'),
					fieldname: 'end_date',
					fieldtype: 'Date',
					default: frappe.datetime.year_end(),
					reqd: 1
				},
				{
					label: __('Description'),
					fieldname: 'description',
					fieldtype: 'Text'
				}
			],
			primary_action_label: __('Create Goal'),
			primary_action: (values) => {
				frappe.call({
					method: 'verenigingen.verenigingen.page.membership_analytics.membership_analytics.create_goal',
					args: {
						goal_data: values
					},
					callback: (r) => {
						if (r.message) {
							frappe.show_alert({
								message: __('Goal created successfully'),
								indicator: 'green'
							});
							d.hide();
							this.refresh_dashboard();
						}
					}
				});
			}
		});
		d.show();
	}

	update_target_field_label(dialog, goal_type) {
		if (!goal_type) {
			return;
		}

		const percentage_goals = ['Retention Rate', 'Churn Reduction'];
		const is_percentage = percentage_goals.includes(goal_type);

		let label;
		let description;

		if (is_percentage) {
			label = __('Target Value (%)');
			description = __('Enter percentage as a number (e.g., 85 for 85%)');
		} else {
			switch (goal_type) {
				case 'Revenue Growth':
					label = __('Target Revenue');
					description = __('Enter target revenue amount (e.g., 50000)');
					break;
				case 'Member Count Growth':
					label = __('Target Net Growth');
					description = __('Enter target number of new members (e.g., 100)');
					break;
				case 'New Member Acquisition':
					label = __('Target New Members');
					description = __('Enter target number of new member acquisitions (e.g., 150)');
					break;
				case 'Chapter Expansion':
					label = __('Target New Chapters');
					description = __('Enter target number of new chapters with active members (e.g., 5)');
					break;
				default:
					label = __('Target Value');
					description = __('Enter target value as a number');
			}
		}

		dialog.set_df_property('target_value', 'label', label);
		dialog.set_df_property('target_value', 'description', description);
	}

	edit_goal(goal_name) {
		// Fetch the goal data first
		frappe.call({
			method: 'frappe.client.get',
			args: {
				doctype: 'Membership Goal',
				name: goal_name
			},
			callback: (r) => {
				if (r.message) {
					const goal = r.message;

					const d = new frappe.ui.Dialog({
						title: __('Edit Membership Goal'),
						fields: [
							{
								label: __('Goal Name'),
								fieldname: 'goal_name',
								fieldtype: 'Data',
								default: goal.goal_name,
								reqd: 1
							},
							{
								label: __('Goal Type'),
								fieldname: 'goal_type',
								fieldtype: 'Select',
								options: [
									'Member Count Growth',
									'Revenue Growth',
									'Retention Rate',
									'New Member Acquisition',
									'Churn Reduction',
									'Chapter Expansion'
								],
								default: goal.goal_type,
								reqd: 1,
								onchange: () => {
									const goal_type = d.get_value('goal_type');
									this.update_target_field_label(d, goal_type);
								}
							},
							{
								label: __('Target Value'),
								fieldname: 'target_value',
								fieldtype: 'Float',
								default: goal.target_value,
								reqd: 1,
								description: __('Enter number or percentage based on goal type')
							},
							{
								label: __('Goal Year'),
								fieldname: 'goal_year',
								fieldtype: 'Int',
								default: goal.goal_year,
								reqd: 1
							},
							{
								label: __('Start Date'),
								fieldname: 'start_date',
								fieldtype: 'Date',
								default: goal.start_date,
								reqd: 1
							},
							{
								label: __('End Date'),
								fieldname: 'end_date',
								fieldtype: 'Date',
								default: goal.end_date,
								reqd: 1
							},
							{
								label: __('Description'),
								fieldname: 'description',
								fieldtype: 'Text',
								default: goal.description
							}
						],
						primary_action_label: __('Update Goal'),
						primary_action: (values) => {
							frappe.call({
								method: 'frappe.client.set_value',
								args: {
									doctype: 'Membership Goal',
									name: goal_name,
									fieldname: values
								},
								callback: (resp) => {
									if (resp.message) {
										frappe.show_alert({
											message: __('Goal updated successfully'),
											indicator: 'green'
										});
										d.hide();
										this.refresh_dashboard();
									}
								}
							});
						}
					});

					d.show();
					// Update label based on initial goal type
					this.update_target_field_label(d, goal.goal_type);
				}
			}
		});
	}

	delete_goal(goal_name) {
		frappe.confirm(__('Are you sure you want to delete this goal?'), () => {
			frappe.call({
				method: 'frappe.client.delete',
				args: {
					doctype: 'Membership Goal',
					name: goal_name
				},
				callback: (r) => {
					frappe.show_alert({
						message: __('Goal deleted successfully'),
						indicator: 'green'
					});
					this.refresh_dashboard();
				}
			});
		});
	}

	// Helper functions
	format_number(num) {
		return num.toLocaleString();
	}

	format_growth_number(num) {
		const formatted = this.format_number(Math.abs(num));
		if (num > 0) {
			return `<span class="text-success">+${formatted}</span>`;
		} else if (num < 0) {
			return `<span class="text-danger">-${formatted}</span>`;
		}
		return formatted;
	}

	format_currency(amount) {
		return format_currency(amount, frappe.defaults.get_default('currency') || 'EUR');
	}

	format_goal_value(value, goal_type) {
		if (goal_type.includes('Rate') || goal_type.includes('Percentage')) {
			return `${value.toFixed(1)}%`;
		} else if (goal_type.includes('Revenue')) {
			return this.format_currency(value);
		}
		return this.format_number(value);
	}

	get_insight_icon(type) {
		const icons = {
			success: 'check-circle',
			warning: 'exclamation-triangle',
			danger: 'exclamation-circle',
			info: 'info-circle'
		};
		return icons[type] || 'info-circle';
	}

	render_segmentation(segmentation) {
		console.log('Rendering segmentation data:', segmentation);

		// Render chapter segmentation
		if (segmentation.by_chapter) {
			this.render_segmentation_chart(
				'chapter-segmentation-chart',
				segmentation.by_chapter,
				'Chapter Distribution'
			);
		}

		// Render chapter growth over time
		console.log('Chapter growth over time data:', segmentation.chapter_growth_over_time);
		if (segmentation.chapter_growth_over_time) {
			this.render_chapter_growth_over_time_chart(segmentation.chapter_growth_over_time);
		} else {
			console.warn('No chapter_growth_over_time data in segmentation');
		}

		// Render age segmentation
		if (segmentation.by_age) {
			this.render_segmentation_chart(
				'age-segmentation-chart',
				segmentation.by_age,
				'Age Distribution',
				false // Don't sort - use backend order (by age)
			);
		}

		// Render volunteer participation by chapter
		if (segmentation.volunteer_participation_by_chapter) {
			this.render_volunteer_participation_chart(segmentation.volunteer_participation_by_chapter);
		}
	}

	render_segmentation_chart(elementId, data, _title, sortBySize = true) {
		const container = $(`#${elementId}`);
		if (!container.length) {
			return;
		}

		// Sort by total members descending and take top 10, unless sortBySize is false
		let sortedData = data;
		if (sortBySize) {
			data.sort((a, b) => b.total_members - a.total_members);
			sortedData = data.slice(0, 10);
			if (data.length > 10) {
				const others = data.slice(10).reduce((sum, d) => sum + d.total_members, 0);
				sortedData.push({ name: __('Other chapters'), total_members: others });
			}
		} else {
			// Use the order from backend (e.g., age order)
			sortedData = data.slice(0, 15); // Show up to 15 age groups
		}

		const chartData = {
			labels: sortedData.map((d) => this.chart_text(this.group_name(d.name))),
			datasets: [
				{
					name: __('Total Members'),
					values: sortedData.map((d) => d.total_members)
				}
			]
		};

		this.draw_chart(elementId, {
			data: chartData,
			type: 'bar',
			height: 250,
			colors: ['#5e64ff'],
			axisOptions: {
				xAxisMode: 'tick',
				xIsSeries: true
			},
			truncateLegends: true,
			valuesOverPoints: false
		});
	}

	render_volunteer_participation_chart(data) {
		const container = $('#volunteer-participation-chart');
		console.log('Volunteer participation data:', data);
		if (!container.length) {
			console.error('Volunteer participation chart container not found');
			return;
		}
		if (!data || data.length === 0) {
			console.log('No volunteer participation data available');
			container.html('<p class="text-muted">No volunteer participation data available</p>');
			return;
		}

		// Sort by chapter name
		const sortedData = data.sort((a, b) => a.chapter.localeCompare(b.chapter));

		const chartData = {
			labels: sortedData.map((d) => this.chart_text(this.group_name(d.chapter))),
			datasets: [
				{
					name: __('Volunteers'),
					values: sortedData.map((d) => d.volunteers)
				},
				{
					name: __('Non-Volunteers'),
					values: sortedData.map((d) => d.non_volunteers)
				}
			]
		};

		// Calculate dynamic y-axis max (20% above highest stacked value)
		const maxValue = Math.max(...sortedData.map((d) => d.volunteers + d.non_volunteers));
		const yMax = Math.ceil(maxValue * 1.2);

		this.draw_chart('volunteer-participation-chart', {
			data: chartData,
			type: 'bar',
			height: 250,
			colors: ['#28a745', '#6c757d'],
			axisOptions: {
				xAxisMode: 'tick',
				xIsSeries: true,
				yAxisMax: yMax
			},
			barOptions: {
				stacked: 1
			}
		});
	}

	render_chapter_growth_over_time_chart(data) {
		const container = $('#region-segmentation-chart');
		console.log('Chapter growth over time data:', data);
		if (!container.length) {
			console.error('Chapter growth chart container not found');
			return;
		}
		if (!data || !data.chapters || data.chapters.length === 0) {
			console.log('No chapter growth data available');
			container.html('<p class="text-muted">No chapter growth data available</p>');
			return;
		}

		// Build datasets - one line per chapter
		const datasets = [];

		// Generate distinct colors for each chapter
		const colors = [
			'#5e64ff',
			'#00d2d3',
			'#28a745',
			'#ffc107',
			'#dc3545',
			'#6610f2',
			'#fd7e14',
			'#20c997',
			'#17a2b8',
			'#6c757d',
			'#e83e8c',
			'#007bff',
			'#28a745',
			'#17a2b8',
			'#ffc107'
		];

		// Find the common date range (all dates from all chapters)
		const allDates = new Set();
		data.chapters.forEach((chapter) => {
			if (data.time_series[chapter]) {
				data.time_series[chapter].forEach((point) => {
					allDates.add(point.date);
				});
			}
		});
		const sortedDates = Array.from(allDates).sort();

		// Calculate final member count for each chapter for sorting
		const chapterWithFinalCount = data.chapters.map((chapter) => {
			const chapterData = data.time_series[chapter] || [];
			const finalCount = chapterData.length > 0 ? chapterData[chapterData.length - 1].member_count : 0;
			return { chapter, finalCount };
		});

		// Sort chapters by final member count descending
		chapterWithFinalCount.sort((a, b) => b.finalCount - a.finalCount);

		// Create a dataset for each chapter in sorted order
		chapterWithFinalCount.forEach(({ chapter }, idx) => {
			const chapterData = data.time_series[chapter] || [];

			// Create a map for quick lookup
			const dataMap = {};
			chapterData.forEach((point) => {
				dataMap[point.date] = point.member_count;
			});

			// Build values array matching sortedDates
			const values = sortedDates.map((date) => dataMap[date] ?? null);

			datasets.push({
				name: this.chart_text(this.group_name(chapter)),
				values,
				chartType: 'line'
			});
		});

		const chartData = {
			labels: sortedDates.map((date) => {
				// Format date as "MMM YYYY" for readability
				const d = new Date(date);
				return d.toLocaleDateString('en-US', { year: 'numeric', month: 'short' });
			}),
			datasets
		};

		// Calculate dynamic y-axis max (20% above highest value across all chapters)
		const maxValue = Math.max(...datasets.flatMap((ds) => ds.values.filter((v) => v !== null)));
		const yMax = Math.ceil(maxValue * 1.2);

		this.draw_chart('region-segmentation-chart', {
			data: chartData,
			type: 'line',
			height: 250,
			colors: colors.slice(0, chapterWithFinalCount.length),
			axisOptions: {
				xAxisMode: 'tick',
				xIsSeries: true,
				yAxisMax: yMax
			},
			lineOptions: {
				regionFill: 0,
				hideDots: 1,
				heatline: 0
			},
			tooltipOptions: {
				formatTooltipY: (d) => `${d} members`
			}
		});
	}

	render_cohort_analysis(cohortData) {
		const container = $('#cohort-heatmap');
		if (!container.length) {
			return;
		}

		// Create heatmap data
		const heatmapData = {
			labels: {
				months: ['M0', 'M1', 'M2', 'M3', 'M4', 'M5', 'M6', 'M7', 'M8', 'M9', 'M10', 'M11'],
				cohorts: cohortData.map((c) => c.cohort)
			},
			datasets: []
		};

		// Build dataset for heatmap
		cohortData.forEach((cohort, idx) => {
			const values = [];
			for (let i = 0; i < 12; i++) {
				const retention = cohort.retention.find((r) => r.month === i);
				values.push(retention ? retention.rate : null);
			}
			heatmapData.datasets.push({
				name: cohort.cohort,
				values
			});
		});

		// Render as a table for now (Frappe Charts doesn't have native heatmap)
		this.render_cohort_table(cohortData);
	}

	render_cohort_table(cohortData) {
		const container = $('#cohort-heatmap');
		container.empty();

		if (!cohortData || cohortData.length === 0) {
			container.html('<p class="text-muted">No cohort data available</p>');
			return;
		}

		// Detect interval type (monthly, quarterly, or yearly)
		const firstRetention = cohortData[0].retention.length > 0 ? cohortData[0].retention[0] : null;
		const isYearly = firstRetention && 'year' in firstRetention;
		const isQuarterly = firstRetention && 'quarter' in firstRetention;

		let maxPeriods;
		let periodKey;
		let periodLabel;
		if (isYearly) {
			maxPeriods = 10;
			periodKey = 'year';
			periodLabel = 'Y';
		} else if (isQuarterly) {
			maxPeriods = 12;
			periodKey = 'quarter';
			periodLabel = 'Q';
		} else {
			maxPeriods = 12;
			periodKey = 'month';
			periodLabel = 'M';
		}

		let tableHtml = `
            <table class="table table-bordered table-sm cohort-table">
                <thead>
                    <tr>
                        <th>Cohort</th>
                        <th>Size</th>`;

		// Add period headers
		for (let i = 0; i < maxPeriods; i++) {
			tableHtml += `<th>${periodLabel}${i}</th>`;
		}
		tableHtml += '</tr></thead><tbody>';

		// Add cohort rows
		cohortData.forEach((cohort) => {
			tableHtml += `<tr>
                <td><strong>${frappe.utils.escape_html(cohort.cohort)}</strong></td>
                <td>${cohort.initial}</td>`;

			for (let i = 0; i < maxPeriods; i++) {
				const retention = cohort.retention.find((r) => r[periodKey] === i);
				if (retention) {
					const rate = retention.rate;
					const colorClass =
						rate >= 80 ? 'bg-success' : rate >= 60 ? 'bg-info' : rate >= 40 ? 'bg-warning' : 'bg-danger';
					tableHtml += `<td class="${colorClass} text-white" title="${retention.count} members">${rate.toFixed(0)}%</td>`;
				} else {
					tableHtml += '<td class="text-muted">-</td>';
				}
			}
			tableHtml += '</tr>';
		});

		tableHtml += '</tbody></table>';
		container.html(tableHtml);
	}

	/**
	 * @method export_data
	 * @description Downloads the figures of the page, with the same choices, as a file
	 *
	 * The server answers with the file itself, so this posts a form: frappe.call only reads JSON.
	 * A refusal opens in the new tab and leaves the page as it is.
	 *
	 * @param {string} format - 'excel' (four sheets) or 'csv' (summary and growth trend)
	 */
	export_data(format) {
		window.open_url_post(
			'/api/method/verenigingen.verenigingen.page.membership_analytics.membership_analytics.export_dashboard_data',
			{
				year: this.filters.year,
				period: this.filters.period,
				cohort_interval: this.filters.cohort_interval,
				filters: this.filters,
				format
			},
			true
		);
	}

	create_snapshot() {
		frappe.confirm(__('Create a snapshot of current analytics data?'), () => {
			frappe.call({
				method: 'verenigingen.verenigingen.doctype.membership_analytics_snapshot.membership_analytics_snapshot.create_snapshot',
				args: {
					snapshot_type: 'Daily',
					specific_date: frappe.datetime.nowdate()
				},
				callback: (r) => {
					if (r.message) {
						frappe.show_alert({
							message: __('Snapshot created successfully'),
							indicator: 'green'
						});
					}
				}
			});
		});
	}

	/**
	 * @method show_predictive_analytics
	 * @description Displays advanced predictive analytics dialog with machine learning insights
	 *
	 * Launches a comprehensive predictive analytics interface featuring 12-month
	 * membership growth forecasts, revenue projections, scenario modeling, and
	 * churn risk analysis. Integrates machine learning algorithms for strategic planning.
	 *
	 * Predictive Analytics Features:
	 * - Member growth forecasting with confidence intervals
	 * - Revenue projection based on membership trends
	 * - Multiple growth scenarios (conservative, optimistic, aggressive)
	 * - Churn risk identification and member retention analytics
	 * - Cohort behavior prediction and lifecycle modeling
	 * - Actionable recommendations for membership optimization
	 *
	 * Machine Learning Integration:
	 * - Time series analysis for trend extrapolation
	 * - Regression models for revenue forecasting
	 * - Classification algorithms for churn prediction
	 * - Clustering analysis for member segmentation
	 * - Anomaly detection for unusual membership patterns
	 *
	 * Strategic Planning Support:
	 * - Goal setting with data-driven targets
	 * - Resource allocation recommendations
	 * - Risk mitigation strategies
	 * - Market opportunity identification
	 * - Performance benchmarking and optimization
	 *
	 * @param {number} [months_ahead=12] - Forecast horizon in months
	 * @throws {Error} If ML backend is unavailable or data insufficient for predictions
	 * @since 2.0.0
	 *
	 * @example
	 * // Triggered by Predictive Analytics button
	 * $('#btn-predictive').on('click', () => this.show_predictive_analytics());
	 */
	show_predictive_analytics() {
		frappe.dom.freeze('Loading predictive analytics...');

		frappe.call({
			method: 'verenigingen.verenigingen.page.membership_analytics.predictive_analytics.get_predictive_analytics',
			args: {
				months_ahead: 12
			},
			callback: (r) => {
				frappe.dom.unfreeze();
				if (r.message) {
					this.render_predictive_dialog(r.message);
				}
			},
			error: () => {
				frappe.dom.unfreeze();
				frappe.msgprint(__('Error loading predictive analytics'));
			}
		});
	}

	render_predictive_dialog(data) {
		const dialog = new frappe.ui.Dialog({
			title: __('Predictive Analytics'),
			size: 'extra-large',
			fields: [
				{
					fieldname: 'content',
					fieldtype: 'HTML'
				}
			],
			primary_action_label: __('Close'),
			primary_action: () => dialog.hide(),
			// A chart needs its place in the page, which is there only when the window has appeared.
			on_page_show: () => this.render_predictive_charts(dialog.fields_dict.content.$wrapper, data)
		});

		const html = this.build_predictive_html(data);
		dialog.fields_dict.content.$wrapper.html(html);
		dialog.show();
	}

	render_predictive_charts($content, data) {
		// Look in this window only: Frappe leaves an earlier one in the page, with the same ids.
		// Without enough data for a chart it has no place in the window.
		const draw = (selector, render, chart_data) =>
			$content
				.find(selector)
				.toArray()
				.forEach((element) => render.call(this, element, chart_data));

		draw('#member-forecast-chart', this.render_forecast_chart, data.member_growth_forecast);
		draw('#revenue-forecast-chart', this.render_revenue_forecast_chart, data.revenue_forecast);
		draw('#scenarios-chart', this.render_scenarios_chart, data.growth_scenarios);
	}

	build_predictive_html(data) {
		// Handle member growth forecast section
		let memberGrowthSection = '';
		if (data.member_growth_forecast && data.member_growth_forecast.error) {
			memberGrowthSection = `
                <div class="section">
                    <h4>${__('Member Growth Forecast')}</h4>
                    <div class="alert alert-warning">
                        <i class="fa fa-exclamation-triangle"></i> ${frappe.utils.escape_html(data.member_growth_forecast.error)}
                    </div>
                </div>`;
		} else if (data.member_growth_forecast && data.member_growth_forecast.metrics) {
			memberGrowthSection = `
                <div class="section">
                    <h4>${__('Member Growth Forecast')}</h4>
                    <div class="row">
                        <div class="col-md-8">
                            <div id="member-forecast-chart" style="height: 300px;"></div>
                        </div>
                        <div class="col-md-4">
                            <div class="forecast-metrics">
                                <div class="metric-card">
                                    <h6>${__('Current Members')}</h6>
                                    <h3>${this.format_number(data.member_growth_forecast.metrics.current_members)}</h3>
                                </div>
                                <div class="metric-card">
                                    <h6>${__('Forecast Members (12m)')}</h6>
                                    <h3>${this.format_number(data.member_growth_forecast.metrics.forecast_members)}</h3>
                                </div>
                                <div class="metric-card">
                                    <h6>${__('Expected Growth')}</h6>
                                    <h3>${this.format_growth_number(data.member_growth_forecast.metrics.expected_growth)}</h3>
                                    <small>${data.member_growth_forecast.metrics.growth_rate}%</small>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>`;
		} else {
			memberGrowthSection = `
                <div class="section">
                    <h4>${__('Member Growth Forecast')}</h4>
                    <div class="alert alert-info">
                        <i class="fa fa-info-circle"></i> No member growth forecast data available.
                    </div>
                </div>`;
		}

		// Handle revenue forecast section
		let revenueForecastSection = '';
		if (data.revenue_forecast && data.revenue_forecast.error) {
			revenueForecastSection = `
                <div class="section mt-4">
                    <h4>${__('Revenue Forecast')}</h4>
                    <div class="alert alert-warning">
                        <i class="fa fa-exclamation-triangle"></i> ${frappe.utils.escape_html(data.revenue_forecast.error)}
                    </div>
                </div>`;
		} else if (data.revenue_forecast && data.revenue_forecast.annual_projection !== undefined) {
			revenueForecastSection = `
                <div class="section mt-4">
                    <h4>${__('Revenue Forecast')}</h4>
                    <div class="row">
                        <div class="col-md-8">
                            <div id="revenue-forecast-chart" style="height: 300px;"></div>
                        </div>
                        <div class="col-md-4">
                            <div class="forecast-metrics">
                                <div class="metric-card">
                                    <h6>${__('Annual Projection')}</h6>
                                    <h3>${this.format_currency(data.revenue_forecast.annual_projection)}</h3>
                                </div>
                                <div class="metric-card">
                                    <h6>${__('Avg Member Value')}</h6>
                                    <h3>${this.format_currency(data.revenue_forecast.avg_member_value)}</h3>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>`;
		} else {
			revenueForecastSection = `
                <div class="section mt-4">
                    <h4>${__('Revenue Forecast')}</h4>
                    <div class="alert alert-info">
                        <i class="fa fa-info-circle"></i> No revenue forecast data available.
                    </div>
                </div>`;
		}

		// Handle other sections with error checking
		let growthScenariosSection = '';
		if (data.growth_scenarios && data.growth_scenarios.scenarios) {
			growthScenariosSection = `
                <div class="section mt-4">
                    <h4>${__('Growth Scenarios')}</h4>
                    <div id="scenarios-chart" style="height: 300px;"></div>
                    <div class="scenarios-grid mt-3">
                        ${this.build_scenarios_html(data.growth_scenarios)}
                    </div>
                </div>`;
		} else if (data.growth_scenarios && data.growth_scenarios.error) {
			growthScenariosSection = `
                <div class="section mt-4">
                    <h4>${__('Growth Scenarios')}</h4>
                    <div class="alert alert-warning">
                        <i class="fa fa-exclamation-triangle"></i> ${frappe.utils.escape_html(data.growth_scenarios.error)}
                    </div>
                </div>`;
		} else {
			growthScenariosSection = `
                <div class="section mt-4">
                    <h4>${__('Growth Scenarios')}</h4>
                    <div class="alert alert-info">
                        <i class="fa fa-info-circle"></i> No growth scenarios data available.
                    </div>
                </div>`;
		}

		let churnAnalysisSection = '';
		if (data.churn_risk_analysis && data.churn_risk_analysis.statistics) {
			churnAnalysisSection = `
                <div class="section mt-4">
                    <h4>${__('Churn Risk Analysis')}</h4>
                    <div class="row">
                        <div class="col-md-4">
                            <div class="risk-summary">
                                <h6>${__('At-Risk Members')}</h6>
                                <div class="risk-stats">
                                    <div class="risk-stat high-risk">
                                        <span class="label">${__('High Risk')}</span>
                                        <span class="value">${data.churn_risk_analysis.statistics.high_risk || 0}</span>
                                    </div>
                                    <div class="risk-stat medium-risk">
                                        <span class="label">${__('Medium Risk')}</span>
                                        <span class="value">${data.churn_risk_analysis.statistics.medium_risk || 0}</span>
                                    </div>
                                    <div class="risk-stat low-risk">
                                        <span class="label">${__('Low Risk')}</span>
                                        <span class="value">${data.churn_risk_analysis.statistics.low_risk || 0}</span>
                                    </div>
                                </div>
                            </div>
                        </div>
                        <div class="col-md-8">
                            <h6>${__('High Risk Members')}</h6>
                            <div class="risk-members-list">
                                ${this.build_risk_members_html(data.churn_risk_analysis.high_risk_members || [])}
                            </div>
                        </div>
                    </div>
                </div>`;
		} else {
			churnAnalysisSection = `
                <div class="section mt-4">
                    <h4>${__('Churn Risk Analysis')}</h4>
                    <div class="alert alert-info">
                        <i class="fa fa-info-circle"></i> No churn risk analysis data available.
                    </div>
                </div>`;
		}

		let recommendationsSection = '';
		if (data.recommendations && data.recommendations.length > 0) {
			recommendationsSection = `
                <div class="section mt-4">
                    <h4>${__('Recommendations')}</h4>
                    <div class="recommendations-list">
                        ${this.build_recommendations_html(data.recommendations)}
                    </div>
                </div>`;
		} else {
			recommendationsSection = `
                <div class="section mt-4">
                    <h4>${__('Recommendations')}</h4>
                    <div class="alert alert-info">
                        <i class="fa fa-info-circle"></i> No recommendations available.
                    </div>
                </div>`;
		}

		const filterNote = this.has_member_filter()
			? `<p class="text-muted">${__('The filters do not apply to these forecasts. They cover all members.')}</p>`
			: '';

		const methodNote = __(
			'These figures only carry the past forward: the forecast draws a curve through the last 36 months, and the scenarios let the members grow as fast as the number of new members did. The revenue forecast also uses assumed seasons, not measured ones. Use all of this as an impression, not for a target or a budget.'
		);

		return `
            <div class="predictive-analytics-content">
                <p class="text-muted method-note">${methodNote}</p>
                ${filterNote}
                ${memberGrowthSection}
                ${revenueForecastSection}
                ${growthScenariosSection}
                ${churnAnalysisSection}
                ${recommendationsSection}
            </div>

            <style>
                .predictive-analytics-content {
                    padding: 20px;
                }
                .section {
                    background: #f8f9fa;
                    padding: 20px;
                    border-radius: 8px;
                    margin-bottom: 20px;
                }
                .metric-card {
                    background: white;
                    padding: 15px;
                    border-radius: 8px;
                    margin-bottom: 15px;
                    box-shadow: 0 1px 3px rgba(0,0,0,0.1);
                }
                .metric-card h6 {
                    color: #6c757d;
                    font-size: 12px;
                    margin-bottom: 10px;
                }
                .metric-card h3 {
                    margin: 0;
                    font-size: 24px;
                }
                .risk-stats {
                    display: flex;
                    gap: 10px;
                }
                .risk-stat {
                    flex: 1;
                    padding: 10px;
                    border-radius: 8px;
                    text-align: center;
                }
                .high-risk { background: #fee; color: #d9534f; }
                .medium-risk { background: #fff3cd; color: #856404; }
                .low-risk { background: #d4edda; color: #155724; }
                .scenarios-grid {
                    display: grid;
                    grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
                    gap: 15px;
                }
                .scenario-card {
                    background: white;
                    padding: 15px;
                    border-radius: 8px;
                    box-shadow: 0 1px 3px rgba(0,0,0,0.1);
                }
                .recommendation-item {
                    background: white;
                    padding: 15px;
                    border-radius: 8px;
                    margin-bottom: 15px;
                    box-shadow: 0 1px 3px rgba(0,0,0,0.1);
                }
                .priority-badge {
                    display: inline-block;
                    padding: 4px 8px;
                    border-radius: 4px;
                    font-size: 11px;
                    font-weight: 600;
                    text-transform: uppercase;
                }
                .priority-critical { background: #d9534f; color: white; }
                .priority-high { background: #f0ad4e; color: white; }
                .priority-medium { background: #5bc0de; color: white; }
            </style>
        `;
	}

	build_scenarios_html(scenarios) {
		let html = '';
		for (const [, scenario] of Object.entries(scenarios.scenarios)) {
			html += `
                <div class="scenario-card">
                    <h5>${frappe.utils.escape_html(scenario.name)}</h5>
                    <p class="text-muted small">${frappe.utils.escape_html(scenario.description)}</p>
                    <div class="scenario-stats">
                        <div><strong>${__('Growth Rate')}:</strong> ${scenario.growth_rate.toFixed(1)}%</div>
                        <div><strong>${__('Year 1')}:</strong> ${this.format_number(scenario.projections.year_1.members)} members</div>
                        <div><strong>${__('Revenue')}:</strong> ${this.format_currency(scenario.projections.year_1.revenue)}</div>
                    </div>
                </div>
            `;
		}
		return html;
	}

	build_risk_members_html(members) {
		if (!members || members.length === 0) {
			return `<p class="text-muted">${__('No high-risk members identified')}</p>`;
		}

		let html =
			'<table class="table table-sm"><thead><tr><th>Member</th><th>Risk Score</th><th>Factors</th><th>Action</th></tr></thead><tbody>';
		members.forEach((member) => {
			html += `
                <tr>
                    <td>${verenigingen.utils.escapeTextOnce(member.member_name)}</td>
                    <td>${(member.risk_score * 100).toFixed(0)}%</td>
                    <td>${member.risk_factors.map((factor) => verenigingen.utils.escapeTextOnce(factor)).join(', ')}</td>
                    <td><small>${verenigingen.utils.escapeTextOnce(member.recommended_action)}</small></td>
                </tr>
            `;
		});
		html += '</tbody></table>';
		return html;
	}

	build_recommendations_html(recommendations) {
		let html = '';
		recommendations.forEach((rec) => {
			html += `
                <div class="recommendation-item">
                    <div class="d-flex justify-content-between align-items-start mb-2">
                        <h5>${frappe.utils.escape_html(rec.recommendation)}</h5>
                        <span class="priority-badge priority-${frappe.utils.escape_html(rec.priority.toLowerCase())}">${frappe.utils.escape_html(rec.priority)}</span>
                    </div>
                    <p class="text-muted">${frappe.utils.escape_html(rec.impact)}</p>
                    <h6>${__('Actions')}:</h6>
                    <ul class="mb-0">
                        ${rec.actions.map((action) => `<li>${frappe.utils.escape_html(action)}</li>`).join('')}
                    </ul>
                </div>
            `;
		});
		return html;
	}

	render_forecast_chart(element, forecast) {
		if (!forecast || !forecast.forecast) {
			return;
		}

		const chartData = {
			labels: [...forecast.historical_trend.months, ...forecast.forecast.months],
			datasets: [
				{
					name: __('Historical'),
					values: [...forecast.historical_trend.values, ...Array(forecast.forecast.values.length).fill(null)]
				},
				{
					name: __('Forecast'),
					values: [...Array(forecast.historical_trend.values.length).fill(null), ...forecast.forecast.values]
				}
			]
		};

		new frappe.Chart(element, {
			data: chartData,
			// A missing value is drawn as 0: a line would fall to it where the forecast begins.
			type: 'bar',
			barOptions: { stacked: 1 },
			height: 300,
			colors: ['#5e64ff', '#00d2d3'],
			axisOptions: {
				xAxisMode: 'tick',
				xIsSeries: true
			}
		});
	}

	render_revenue_forecast_chart(element, forecast) {
		if (!forecast || !forecast.monthly_forecast) {
			return;
		}

		const chartData = {
			labels: forecast.monthly_forecast.map((d) => d.month),
			datasets: [
				{
					name: __('Monthly Revenue'),
					values: forecast.monthly_forecast.map((d) => d.revenue)
				},
				{
					name: __('Cumulative'),
					values: forecast.cumulative_revenue
				}
			]
		};

		new frappe.Chart(element, {
			data: chartData,
			type: 'line',
			height: 300,
			colors: ['#28a745', '#ffc107'],
			axisOptions: {
				xAxisMode: 'tick',
				xIsSeries: true
			},
			format_tooltip_y: (d) => this.format_currency(d)
		});
	}

	render_scenarios_chart(element, scenarios) {
		if (!scenarios || !scenarios.scenarios) {
			return;
		}

		const labels = [];
		const year1Values = [];
		const year3Values = [];

		for (const [, scenario] of Object.entries(scenarios.scenarios)) {
			labels.push(this.chart_text(scenario.name));
			year1Values.push(scenario.projections.year_1.members);
			year3Values.push(scenario.projections.year_3.members);
		}

		const chartData = {
			labels,
			datasets: [
				{
					name: __('Year 1'),
					values: year1Values
				},
				{
					name: __('Year 3'),
					values: year3Values
				}
			]
		};

		new frappe.Chart(element, {
			data: chartData,
			type: 'bar',
			height: 300,
			colors: ['#5e64ff', '#00d2d3'],
			axisOptions: {
				xAxisMode: 'tick',
				xIsSeries: true
			}
		});
	}
}
