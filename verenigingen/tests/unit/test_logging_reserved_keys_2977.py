"""Characterization + consolidation tests for the LogRecord reserved-key handling (#2977).

Three places feed caller keys into ``extra=``. Each keeps its OWN output convention, and this
file pins both for the same input set so a shared helper cannot change what is logged:

* ``utils.error_handling.log_error``: DROPS its legacy reserved keys, prefixes every other key
  with ``ctx_``. That list lacks exc_info/stack_info/message/asctime/taskName/exc_text; those
  are kept (as ``ctx_<key>``) and never raise, because the prefix makes them non-colliding.
* ``MollieLogger``: keeps a reserved key as ``ctx_<key>``, leaves every other key unchanged.

The expected values below are written out literally, not derived from the code under test.
"""

import ast
import logging
import pathlib
import unittest
from unittest.mock import patch

import frappe

from verenigingen.utils.error_handling import log_error
from verenigingen.verenigingen_payments.mollie.utils.logging import MollieLogger

# What log_error has always dropped (its inline list before #2977, plus trace_id).
ERROR_HANDLING_DROPPED = {
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename", "module", "lineno",
    "funcName", "created", "msecs", "relativeCreated", "thread", "threadName", "processName",
    "process", "trace_id",
}  # fmt: skip
# Reserved by LogRecord/makeRecord but NOT in that list.
NEAR_RESERVED = {"exc_info", "stack_info", "message", "asctime", "taskName", "exc_text"}
# Case/prefix variants and ordinary keys: never reserved.
NORMAL = {"Module": "M", "modules": "ms", "ctx_module": "pre", "member": "m-1", "amount": 12.5}


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


class _LoggerCase(unittest.TestCase):
    logger_name = None
    logger_kwargs = {}

    def setUp(self):
        self.std_logger = self._get_logger_2977()
        self.handler = _Capture()
        self.old_level = self.std_logger.level
        self.std_logger.addHandler(self.handler)
        self.std_logger.setLevel(logging.DEBUG)
        self.addCleanup(self._restore_logger_2977)

    def _get_logger_2977(self):
        return frappe.logger(self.logger_name, **self.logger_kwargs)

    def _restore_logger_2977(self):
        self.std_logger.removeHandler(self.handler)
        self.std_logger.setLevel(self.old_level)

    def _only_record(self):
        self.assertEqual(len(self.handler.records), 1)
        return self.handler.records[0]


class TestErrorHandlingLogErrorOutput2977(_LoggerCase):
    logger_name = "t2977.errh"
    logger_kwargs = {"allow_site": True, "file_count": 50}  # as error_handling.get_logger

    def _log_2977(self, keys):
        with patch.object(frappe, "log_error"):  # Error Log is MyISAM: do not leak a row per test
            log_error(ValueError("boom"), dict(keys), module=self.logger_name)
        return self._only_record()

    def test_legacy_reserved_keys_are_dropped_not_prefixed(self):
        keys = {k: f"v-{k}" for k in ERROR_HANDLING_DROPPED - {"trace_id"}}
        record = self._log_2977(keys)
        for key in keys:
            self.assertFalse(hasattr(record, f"ctx_{key}"), key)
        # and the real LogRecord attribute was not overwritten by the caller's value
        self.assertEqual(record.name, self.std_logger.name)
        self.assertEqual(record.levelname, "ERROR")

    def test_trace_id_in_context_is_adopted_and_not_prefixed(self):
        record = self._log_2977({"trace_id": "caller-trace"})
        self.assertEqual(record.trace_id, "caller-trace")
        self.assertFalse(hasattr(record, "ctx_trace_id"))

    def test_near_reserved_keys_are_kept_prefixed_and_do_not_raise(self):
        keys = {k: f"v-{k}" for k in NEAR_RESERVED}
        record = self._log_2977(keys)
        for key, value in keys.items():
            self.assertEqual(getattr(record, f"ctx_{key}"), value, key)
        self.assertEqual(record.getMessage(), f"[trace_id={record.trace_id}] Error in {self.logger_name}: boom")

    def test_normal_keys_are_prefixed(self):
        record = self._log_2977(NORMAL)
        for key, value in NORMAL.items():
            self.assertEqual(getattr(record, f"ctx_{key}"), value, key)
        self.assertEqual(getattr(record, "ctx_ctx_module"), "pre")

    def test_own_fields_survive(self):
        record = self._log_2977({"member": "m-1"})
        self.assertEqual(record.error_type, "ValueError")
        self.assertEqual(record.error_message, "boom")


class TestMollieLoggerOutput2977(_LoggerCase):
    logger_name = "mollie"

    def test_reserved_and_near_reserved_keys_are_kept_as_ctx(self):
        # "message" is MollieLogger.info's own positional parameter, so it cannot arrive as a kwarg
        keys = {k: f"v-{k}" for k in (ERROR_HANDLING_DROPPED - {"trace_id"}) | (NEAR_RESERVED - {"message"})}
        MollieLogger("t2977").info("m", **keys)
        record = self._only_record()
        for key, value in keys.items():
            self.assertEqual(getattr(record, f"ctx_{key}"), value, key)
        self.assertEqual(record.name, self.std_logger.name)

    def test_non_reserved_keys_are_unchanged_and_not_prefixed(self):
        keys = {**NORMAL, "trace_id": "t-1"}
        MollieLogger("t2977").info("m", **keys)
        record = self._only_record()
        for key, value in keys.items():
            self.assertEqual(getattr(record, key), value, key)
        # ctx_module was passed as a normal key: it must not be double-prefixed or lost
        self.assertFalse(hasattr(record, "ctx_ctx_module"))
        self.assertFalse(hasattr(record, "ctx_trace_id"))


class TestPerformanceMonitorKeys2977(unittest.TestCase):
    def test_extra_keys_do_not_collide_with_log_record_attributes(self):
        from verenigingen.utils import performance_utils

        tree = ast.parse(pathlib.Path(performance_utils.__file__).read_text())
        extra_keys = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "extra" and isinstance(node.value, ast.Dict):
                extra_keys |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
        self.assertIn("func_module", extra_keys)  # control: the scan found the real dict
        reserved = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}
        self.assertEqual(extra_keys & reserved, set())


class TestSharedReservedKeySet2977(unittest.TestCase):
    def test_set_equals_log_record_attributes_on_this_python(self):
        from verenigingen.utils.logging_reserved_keys import LOG_RECORD_RESERVED_KEYS

        record = logging.LogRecord("n", logging.INFO, "p", 1, "m", (), None)
        self.assertEqual(LOG_RECORD_RESERVED_KEYS, set(record.__dict__) | {"message", "asctime"})
        # control: makeRecord really refuses each member, so the set is not merely self-consistent
        logger = logging.getLogger("t2977.makerecord")
        for key in LOG_RECORD_RESERVED_KEYS:
            with self.assertRaises(KeyError, msg=key):
                logger.makeRecord("n", logging.INFO, "p", 1, "m", (), None, extra={key: "x"})
        logger.makeRecord("n", logging.INFO, "p", 1, "m", (), None, extra={"ctx_module": "x"})

    def test_log_error_drop_list_is_the_documented_subset(self):
        from verenigingen.utils.error_handling import _LOG_ERROR_DROPPED_KEYS
        from verenigingen.utils.logging_reserved_keys import LOG_RECORD_RESERVED_KEYS

        self.assertEqual(_LOG_ERROR_DROPPED_KEYS, ERROR_HANDLING_DROPPED)
        self.assertEqual(
            LOG_RECORD_RESERVED_KEYS - _LOG_ERROR_DROPPED_KEYS, NEAR_RESERVED
        )
