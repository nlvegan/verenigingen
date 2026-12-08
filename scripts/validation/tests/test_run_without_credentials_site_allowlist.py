"""run_without_credentials.sh must accept every disposable test site and refuse the rest.

It mutates site config and clears gateway Password fields, so the allowlist is a
safety gate. RWC_CHECK_ONLY=1 makes the script exit 0 right after that gate, so
these tests never touch a site (the module argument is a dummy that never runs).
"""

import os
import subprocess
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "testing" / "run_without_credentials.sh"


def _gate(site):
    env = dict(os.environ, RWC_CHECK_ONLY="1")
    return subprocess.run(
        ["bash", str(SCRIPT), site, "dummy.module"], capture_output=True, text=True, env=env, timeout=30
    )


class TestSiteAllowlist(unittest.TestCase):
    def test_new_sites_14_to_23_are_accepted(self):
        for n in (14, 16, 20, 23):
            with self.subTest(site=n):
                self.assertEqual(_gate(f"test_site_{n}").returncode, 0)

    def test_original_sites_are_accepted(self):
        for site in ("test_site_1", "test_site_9", "test_site_10", "test_site_13", "test_site_fresh"):
            with self.subTest(site=site):
                self.assertEqual(_gate(site).returncode, 0)

    def test_everything_else_is_refused(self):
        for site in (
            "veg11.veganisme.org",
            "test_site_24",
            "test_site_0",
            "test_site_100",
            "test_site_1x",
            "foo",
            "test_site_23a",
            "xtest_site_1",
            "test_site_1/../veg11",
        ):
            with self.subTest(site=site):
                result = _gate(site)
                self.assertEqual(result.returncode, 2)
                self.assertIn("REFUSING", result.stderr)


if __name__ == "__main__":
    unittest.main()
