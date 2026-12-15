"""
#3924: ``EBoekhoudenImportManager._import_mutations`` (reached from the whitelisted
``execute_clean_import`` -> ``clean_import_all``, AFTER all financial data was deleted) passed
``date_from``/``date_to`` to ``EBoekhoudenRESTIterator.fetch_mutations_by_type``, which takes neither.
Every type raised TypeError, which was swallowed into ``results["errors"]``: nothing was imported.

The real iterator and the real ``_process_single_mutation`` run; only the HTTP transport
(``_request_with_retry``) is stubbed, so e-Boekhouden is never called. The manager has no usable company,
so every mutation that reaches processing is reported as a per-mutation error: that is the observable.

Run with:
    bench --site test_site_21 run-tests --app verenigingen \\
        --module verenigingen.tests.e_boekhouden.test_import_manager_mutation_dates_3924
"""

from unittest.mock import MagicMock, patch

from frappe.tests import IntegrationTestCase

from verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator import EBoekhoudenRESTIterator
from verenigingen.e_boekhouden.utils.import_manager import EBoekhoudenImportManager

# 104 has no date: a range must drop it (as start_full_rest_import does); no range keeps it.
DATES = {101: "2024-01-10", 102: "2024-03-15", 103: "2024-06-20", 104: None}


def _response(payload):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = payload
    return response


def _fake_request(self, method, url, params=None, **kwargs):
    if url.endswith("/v1/mutation"):
        if params["offset"] > 0:
            return _response({"items": []})
        return _response({"items": [{"id": i, "type": params["type"]} for i in DATES]})
    mutation_id = int(url.rsplit("/", 1)[1])
    detail = {"id": mutation_id, "type": 3, "amount": 1.0}
    if DATES[mutation_id]:
        detail["date"] = DATES[mutation_id]
    return _response(detail)


def _fake_init(self, settings=None):
    self.base_url = "https://stub.invalid"


class TestImportMutationsDateRange3924(IntegrationTestCase):
    def setUp(self):
        super().setUp()
        self.manager = EBoekhoudenImportManager.__new__(EBoekhoudenImportManager)
        self.manager.company = "Nonexistent Company 3924"
        self.manager.cost_center = None

    def _run(self, from_date=None, to_date=None, mutation_types=(3,)):
        with (
            patch.object(EBoekhoudenRESTIterator, "_init_http_client", _fake_init),
            patch.object(EBoekhoudenRESTIterator, "_request_with_retry", _fake_request),
        ):
            results = self.manager._import_mutations(from_date, to_date, list(mutation_types))
        return results, self._processed_ids(results)

    @staticmethod
    def _processed_ids(results):
        """Ids of the mutations that reached the real ``_process_single_mutation``.

        The fake company cannot book anything, so each one lands in ``errors`` as "Mutation <id>: ...";
        a fetch failure lands there as "Error fetching mutations ..." and is not counted.
        """
        return sorted(
            int(e.split(":")[0].split()[1]) for e in results["errors"] if e.startswith("Mutation ")
        )

    def test_no_range_imports_everything_without_error(self):
        results, seen = self._run()
        self.assertEqual(seen, [101, 102, 103, 104])
        self.assertFalse([e for e in results["errors"] if e.startswith("Error fetching")])

    def test_range_imports_only_mutations_inside_both_bounds(self):
        results, seen = self._run("2024-02-01", "2024-04-30")
        self.assertFalse([e for e in results["errors"] if e.startswith("Error fetching")])
        self.assertEqual(seen, [102])

    def test_from_date_alone_excludes_earlier_mutations(self):
        _, seen = self._run(from_date="2024-03-15")
        self.assertEqual(seen, [102, 103])

    def test_to_date_alone_excludes_later_mutations(self):
        _, seen = self._run(to_date="2024-03-15")
        self.assertEqual(seen, [101, 102])

    def test_opening_balances_are_not_date_filtered(self):
        # Same exemption as start_full_rest_import: type 0 carries the opening position.
        _, seen = self._run("2024-02-01", "2024-04-30", mutation_types=(0,))
        self.assertEqual(seen, [101, 102, 103, 104])

    def test_undated_mutation_is_dropped_when_any_bound_is_given(self):
        for bounds in ((None, "2024-12-31"), ("2024-01-01", None), ("2024-01-01", "2024-12-31")):
            with self.subTest(bounds=bounds):
                _, seen = self._run(*bounds)
                self.assertNotIn(104, seen)
                self.assertIn(102, seen)
