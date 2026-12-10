#!/usr/bin/env python3
"""CI/pre-commit guard: a whitelisted endpoint may answer GET only if it is a declared opt-in.

Detection lives in ``verenigingen/utils/security/get_open_writer_scan.py`` (loaded by file path so this runs
without bench or an installed app). Purely syntactic, no effect analysis, and no baseline: the opt-in list
(GET_OPT_IN: reads and PSP/OAuth redirect callbacks) is the only exception, so there is no file that can go
stale (the push-only fail-on-shrink trap). Scans the app package and the repo-root ``scripts/`` (both are
dispatchable). Exit 0 clean, 1 on findings.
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
    hits = scan.find_get_open_endpoints(
        [(APP_ROOT, "verenigingen"), (os.path.join(REPO_ROOT, "scripts"), "scripts")]
    )
    if not hits:
        print("Every whitelisted endpoint is POST-only or a declared GET opt-in.")
        return 0
    print(f"{len(hits)} whitelisted endpoint(s) answer GET and are not declared GET opt-ins:")
    for hit in hits:
        print(f"  {hit}")
    print(
        "Fix: put a security decorator on the endpoint (POST-only by default) or pass "
        '@frappe.whitelist(methods=["POST"]). GET is for the reads and redirect callbacks listed in GET_OPT_IN.'
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
