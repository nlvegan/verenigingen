const {
	validateExpenseAmount,
	validateExpenseDate,
	calculateExpenseTotals
} = require('../../public/js/expense_validation');

describe('Expense Validation', () => {
	let mockFrappe;

	beforeEach(() => {
		// Mock frappe object
		mockFrappe = {
			_: jest.fn((str) => str),
			__: jest.fn((str) => str),
			throw: jest.fn(),
			msgprint: jest.fn(),
			call: jest.fn(),
			model: {
				get_value: jest.fn(),
				set_value: jest.fn()
			},
			datetime: {
				str_to_obj: jest.fn((str) => new Date(str)),
				nowdate: jest.fn(() => '2024-01-15')
			}
		};
		global.frappe = mockFrappe;
	});

	describe('validateExpenseAmount', () => {
		it('should throw error for zero amount', () => {
			const expense = { amount: 0 };

			expect(() => {
				validateExpenseAmount(expense);
			}).toThrow('Amount must be greater than zero');
		});

		it('should throw error for negative amount', () => {
			const expense = { amount: -10 };

			expect(() => {
				validateExpenseAmount(expense);
			}).toThrow('Amount must be greater than zero');
		});

		it('should allow valid positive amounts', () => {
			const expense = { amount: 25.5 };

			expect(() => {
				validateExpenseAmount(expense);
			}).not.toThrow();
		});

		it('should enforce maximum amount limit', () => {
			const expense = { amount: 10000 };

			expect(() => {
				validateExpenseAmount(expense);
			}).toThrow('Amount exceeds maximum allowed limit');
		});
	});

	describe('validateExpenseDate', () => {
		// Frappe sends dates as local "YYYY-MM-DD" strings, so the tests build their
		// strings from LOCAL date parts. toISOString() gives the UTC date, which differs
		// from the local one for an hour or more every day on any non-UTC box (#4244).
		const pad = (n) => String(n).padStart(2, '0');
		const localYmd = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
		const localYmdOffset = (days) => {
			const d = new Date();
			d.setDate(d.getDate() + days);
			return localYmd(d);
		};

		it('should not allow future dates', () => {
			const expense = { expense_date: localYmdOffset(1) };

			expect(() => {
				validateExpenseDate(expense);
			}).toThrow('Expense date cannot be in the future');
		});

		it("should allow today's date", () => {
			const expense = { expense_date: localYmdOffset(0) };

			expect(() => {
				validateExpenseDate(expense);
			}).not.toThrow();
		});

		it('should allow past dates within limit', () => {
			const expense = { expense_date: localYmdOffset(-30) };

			expect(() => {
				validateExpenseDate(expense);
			}).not.toThrow();
		});

		it('should not allow dates too far in the past', () => {
			const oldDate = new Date();
			oldDate.setFullYear(oldDate.getFullYear() - 2);
			const expense = { expense_date: localYmd(oldDate) };

			expect(() => {
				validateExpenseDate(expense);
			}).toThrow('Expense date is too old');
		});

		// The verdict must not depend on the hour of the day. Pin the clock to every whole
		// UTC hour of one day (plus half hours): whatever zone the runner is in, that
		// covers the hour after local midnight and every hour where the local and UTC
		// dates differ (#4244). A zone cannot be switched from inside a Jest process
		// (process.env.TZ is ignored once the environment is up), so run the file under
		// TZ=Europe/Amsterdam, TZ=America/New_York and TZ=Pacific/Auckland as well.
		describe('today versus tomorrow at every hour of the day', () => {
			afterEach(() => {
				jest.useRealTimers();
			});

			for (let minutes = 0; minutes < 24 * 60; minutes += 30) {
				const utcInstant = Date.UTC(2026, 11, 14, 0, minutes);

				it(`accepts today and refuses tomorrow at ${new Date(utcInstant).toISOString()}`, () => {
					jest.useFakeTimers().setSystemTime(utcInstant);

					expect(() => validateExpenseDate({ expense_date: localYmdOffset(0) })).not.toThrow();
					expect(() => validateExpenseDate({ expense_date: localYmdOffset(1) })).toThrow(
						'Expense date cannot be in the future'
					);
				});
			}
		});
	});

	describe('calculateExpenseTotals', () => {
		it('should calculate totals correctly', () => {
			const expenses = [
				{ amount: 25.5, status: 'Approved' },
				{ amount: 30.0, status: 'Approved' },
				{ amount: 15.0, status: 'Pending' },
				{ amount: 20.0, status: 'Rejected' }
			];

			const totals = calculateExpenseTotals(expenses);

			expect(totals.approved).toBe(55.5);
			expect(totals.pending).toBe(15.0);
			expect(totals.rejected).toBe(20.0);
			expect(totals.total).toBe(90.5);
		});

		it('should handle empty expense list', () => {
			const expenses = [];
			const totals = calculateExpenseTotals(expenses);

			expect(totals.approved).toBe(0);
			expect(totals.pending).toBe(0);
			expect(totals.rejected).toBe(0);
			expect(totals.total).toBe(0);
		});
	});
});
