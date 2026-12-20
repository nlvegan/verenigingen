# tests/frontend

What is here and what runs:

- `setup.js`: Jest `setupFilesAfterEnv` (see `jest.config.js`). Global frappe/jQuery mocks for the suites under `verenigingen/tests/unit/`.
- `test_template_escaping.py`, `integration/test_iban_validation_integration.py`: Python tests (bench test runner), not Jest.

JavaScript tests live in `verenigingen/tests/unit/` (`*.test.js`); that is the only path the npm scripts match
(`npm test`, `npm run test:coverage`). Doctype controller tests go in `verenigingen/tests/unit/doctype/` and load
the real controller through `verenigingen/tests/setup/controller-loader.js`.

Do not add `*.test.js` files elsewhere under `tests/frontend/`: no Jest `testMatch` collects them, so they never run
(#3609, #4394 removed the ones that were stranded here).
