#!/usr/bin/env python3
"""CI/pre-commit ratchet: no whitelisted endpoint may answer GET and change state.

Detection lives in ``verenigingen/utils/security/get_open_writer_scan.py`` (loaded by file path so this runs
without bench or an installed app). The baseline is EMPTY by design: an endpoint that answers GET and reaches a
commit/enqueue/PSP mutation is a failure, full stop, so there is no baseline file that can go stale
(the push-only fail-on-shrink trap). The deliberate GET-by-protocol callbacks live in the scan module's
GET_STATE_CHANGING_ALLOWLIST. Exit 0 clean, 1 on findings.
"""

import importlib.util
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
APP_ROOT = os.path.join(REPO_ROOT, "verenigingen")
SCAN_PATH = os.path.join(APP_ROOT, "utils", "security", "get_open_writer_scan.py")


def main() -> int:
    spec = importlib.util.spec_from_file_location("get_open_writer_scan", SCAN_PATH)
    scan = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scan)
    hits = scan.find_get_open_writers(APP_ROOT)
    if not hits:
        print("No whitelisted endpoint answers GET and changes state.")
        return 0
    print(f"{len(hits)} whitelisted endpoint(s) answer GET and reach a commit/enqueue/PSP mutation:")
    for hit in hits:
        print(f"  {hit}")
    print(
        "Fix: put a security decorator on the endpoint (POST-only by default) or pass "
        '@frappe.whitelist(methods=["POST"]). GET is for reads and PSP/OAuth redirect callbacks only.'
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
