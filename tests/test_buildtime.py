"""
Tests for builder/buildtime.py: the BUILD_DATE / BUILD_TIME stamp written into
a copy of the variant's version.c.

    python -m unittest discover -s tests
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "builder"))
import buildtime  # noqa: E402

VERSION_C = (
    '#include "version.h"\n'
    '#define BUILD_DATE "20240101"\n'
    '  #  define   BUILD_TIME   "000000"\n'
    'const char *build_date = BUILD_DATE;\n'
)

# 2026-11-26 13:45:07 UTC
EPOCH = 1795700707


class BuildTimeTest(unittest.TestCase):
    def test_unset_uses_local_time(self):
        local = time.localtime(EPOCH)
        with mock.patch.object(buildtime.time, "localtime", return_value=local) as localtime:
            self.assertEqual(buildtime.build_time({}), local)
            self.assertEqual(buildtime.build_time({"SOURCE_DATE_EPOCH": "  "}), local)
        self.assertEqual(localtime.call_count, 2)

    def test_source_date_epoch_is_utc(self):
        stamp = buildtime.build_time({"SOURCE_DATE_EPOCH": str(EPOCH)})
        self.assertEqual(time.strftime("%Y%m%d %H%M%S", stamp), "20261126 134507")

    def test_malformed_source_date_epoch_fails(self):
        for value in ("yesterday", "1.5", "0x10"):
            with self.assertRaises(ValueError) as cm:
                buildtime.build_time({"SOURCE_DATE_EPOCH": value})
            self.assertIn("SOURCE_DATE_EPOCH", str(cm.exception))

    def test_reads_os_environ_by_default(self):
        with mock.patch.dict(os.environ, {"SOURCE_DATE_EPOCH": str(EPOCH)}):
            self.assertEqual(buildtime.build_time(), time.gmtime(EPOCH))


class GenerateVersionSourceTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="buildtime-")
        self.template = os.path.join(self.dir, "version.c")
        with open(self.template, "w") as f:
            f.write(VERSION_C)
        self.output = os.path.join(self.dir, "build", "FrameworkRUI3Version", "version.c")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def generated(self):
        with open(self.output) as f:
            return f.read()

    def test_fixed_now(self):
        buildtime.generate_version_source(self.template, self.output, now=time.gmtime(EPOCH))
        text = self.generated()
        self.assertIn('#define BUILD_DATE "20261126"', text)
        self.assertIn('  #  define   BUILD_TIME   "134507"', text)
        self.assertIn("const char *build_date = BUILD_DATE;", text)
        # The template itself is left as it was.
        with open(self.template) as f:
            self.assertEqual(f.read(), VERSION_C)

    def test_source_date_epoch_gives_identical_output(self):
        outputs = []
        with mock.patch.dict(os.environ, {"SOURCE_DATE_EPOCH": str(EPOCH)}):
            for _ in range(2):
                buildtime.generate_version_source(self.template, self.output)
                outputs.append(self.generated())
        self.assertEqual(outputs[0], outputs[1])
        self.assertIn('"20261126"', outputs[0])
        self.assertIn('"134507"', outputs[0])

    def test_unset_stamps_local_time(self):
        env = {k: v for k, v in os.environ.items() if k != "SOURCE_DATE_EPOCH"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(buildtime.time, "localtime", return_value=time.gmtime(0)):
            buildtime.generate_version_source(self.template, self.output)
        self.assertIn('#define BUILD_DATE "19700101"', self.generated())


if __name__ == "__main__":
    unittest.main()
