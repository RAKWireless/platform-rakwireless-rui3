"""
Tests for .github/scripts/windows_paths.py, the Windows path checks of CI's
windows-paths job: the paths it makes to an exact length, and how it reads
the platform's stop messages. The checks themselves need Windows.

    python -m unittest discover -s tests
"""

import contextlib
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, ".github", "scripts", "windows_paths.py")
_spec = importlib.util.spec_from_file_location("windows_paths", SCRIPT)
windows_paths = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(windows_paths)
winpaths = windows_paths.winpaths


class PaddedTest(unittest.TestCase):
    def test_exact_lengths(self):
        for base in ("C:\\limits\\c\\core", "C:\\limits\\p\\", "D:\\a\\_temp\\probe-off\\0"):
            for length in range(len(base.rstrip("\\")) + 2, 400):
                path = windows_paths.padded(base, length)
                self.assertEqual(len(path), length, (base, length))
                self.assertTrue(path.startswith(base.rstrip("\\") + "\\"))
                names = path[len(base.rstrip("\\")) + 1:].split("\\")
                self.assertTrue(all(0 < len(name) <= windows_paths.SEGMENT for name in names),
                                (base, length, names))

    def test_shorter_base_gives_another_folder(self):
        # The limit tests put a folder at a limit and one a character longer
        # side by side; neither may be a parent of the other.
        at = windows_paths.padded("C:\\limits\\c\\core", 73)
        over = windows_paths.padded("C:\\limits\\c\\core", 74)
        self.assertFalse(over.startswith(at + "\\"))
        self.assertNotEqual(at, over)

    def test_no_room(self):
        with self.assertRaises(ValueError):
            windows_paths.padded("C:\\limits", 10)
        with self.assertRaises(ValueError):
            windows_paths.padded("C:\\limits", 9)


class FileOfTest(unittest.TestCase):
    def test_length_and_folder(self):
        for length in (259, 260):
            path = windows_paths.file_of("D:\\a\\_temp\\probe-off\\1", length)
            self.assertEqual(len(path), length)
            # The folder keeps room for an 8.3 name, as Windows requires
            # when it creates one with long paths off.
            folder = path.rsplit("\\", 1)[0]
            self.assertLessEqual(len(folder), winpaths.MAX_PATH - winpaths.FOLDER_RESERVE)


class MessagesTest(unittest.TestCase):
    def test_install_stop(self):
        cache = "C:\\limits\\c\\core\\" + "x" * 59 + "\\.cache"
        message = winpaths.install_path_message("framework-rui3-nrf52", cache, 1)
        self.assertTrue(windows_paths.install_stop(message, "framework-rui3-nrf52", len(cache) - 1))
        self.assertFalse(windows_paths.install_stop(message, "framework-rui3-nrf52", len(cache)))
        self.assertFalse(windows_paths.install_stop(message, "framework-rui3-stm32wle", len(cache) - 1))
        packages = winpaths.install_path_message("framework-rui3-nrf52", cache, 1, "packages")
        self.assertFalse(windows_paths.install_stop(packages, "framework-rui3-nrf52", len(cache) - 1))

    def test_build_folder_limit(self):
        build = "C:\\limits\\p\\" + "x" * 94 + "\\.pio\\build"
        message = winpaths.object_path_message(build, 1, "x" * 94)
        self.assertEqual(windows_paths.build_folder_limit("Error: " + message + "\n"),
                         len(build) - 1)
        self.assertIsNone(windows_paths.build_folder_limit("========= [SUCCESS] Took 61.2 seconds"))


class LongestPathsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="windows-paths-")
        self.addCleanup(shutil.rmtree, self.dir)

    def test_longest_paths(self):
        os.makedirs(os.path.join(self.dir, "FrameworkRUI3", "external", "nrfx"))
        os.makedirs(os.path.join(self.dir, "src"))
        for parts in (("FrameworkRUI3", "external", "nrfx", "nrfx_uarte.c.o"), ("src", "main.cpp.o")):
            open(os.path.join(self.dir, *parts), "w").close()
        longest_file, longest_folder = windows_paths.longest_paths(self.dir)
        self.assertEqual(longest_file, len(os.path.join(
            self.dir, "FrameworkRUI3", "external", "nrfx", "nrfx_uarte.c.o")))
        self.assertEqual(longest_folder, len(os.path.join(self.dir, "FrameworkRUI3", "external", "nrfx")))

    def test_empty(self):
        self.assertEqual(windows_paths.longest_paths(os.path.join(self.dir, "missing")), (0, 0))


class LimitsTest(unittest.TestCase):
    def test_core_limit_matches_the_platform_check(self):
        # The core folder the job installs at is the longest one the
        # platform's own check lets through with the packaging budget.
        cache_limit = winpaths.MAX_PATH - winpaths.UNPACK_PREFIX - windows_paths.bsp.PACKAGE_PATH_BUDGET
        core = windows_paths.padded("C:\\limits\\c\\core", cache_limit - len(windows_paths.CACHE_FOLDER))
        budget = windows_paths.bsp.PACKAGE_PATH_BUDGET
        self.assertEqual(winpaths.install_path_overrun(core + "\\.cache", budget), 0)
        self.assertEqual(winpaths.install_path_overrun(core + "x\\.cache", budget), 1)
        self.assertLessEqual(winpaths.package_path_overrun(
            core + "\\packages", windows_paths.PACKAGE, budget), 0)


class MainTest(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "the refusal is for other systems")
    def test_windows_only(self):
        stderr = io.StringIO()
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(stderr):
            windows_paths.main(["registry"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("Windows only", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
