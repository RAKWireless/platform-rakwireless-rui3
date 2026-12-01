"""
Tests for platform.py's Windows pre-install check. platform.py is loaded with
small stand-ins for PlatformIO's PlatformBase and UserSideException, and
winreg is replaced by a stub, so the Windows path runs on any OS. The
framework packages are those of a release made with the packager's Windows
checks, whatever platform.json pins at the moment.

    python -m unittest discover -s tests
"""

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import bsp  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_winpaths import fake_winreg, folder  # noqa: E402

CHECKED_RELEASE = ("v4.3.0_400", 2)
FIRST_STM32_PACKAGE = bsp.asset_url(bsp.DEFAULT_RELEASE_REPO, "stm32wle", "v4.3.0_400")


class UserSideException(Exception):
    pass


class PlatformBase(object):
    """Just what platform.py uses of PlatformIO's PlatformBase."""

    def __init__(self, core, core_dir, installed=(), platform_dir=ROOT, folders=None):
        with open(os.path.join(ROOT, "platform.json")) as f:
            self.packages = json.load(f)["packages"]
        for family, info in bsp.MCU_FAMILIES.items():
            self.packages[info["package"]]["version"] = bsp.asset_url(
                bsp.DEFAULT_RELEASE_REPO, family, *CHECKED_RELEASE)
        self._core = core
        self._installed = set(installed)
        self._platform_dir = platform_dir
        self.config = mock.Mock()
        # PlatformIO's defaults, below the core folder, unless moved.
        options = {"core_dir": core_dir, "cache_dir": core_dir + "\\.cache",
                   "packages_dir": core_dir + "\\packages"}
        options.update(folders or {})
        self.config.get.side_effect = lambda section, option: {
            ("platformio", name): value for name, value in options.items()}[(section, option)]
        self.lookups = []
        self.configured = False

    def board_config(self, board):
        return {"build.core": self._core}

    def get_dir(self):
        return self._platform_dir

    def get_package(self, name):
        self.lookups.append((name, self.packages[name]["version"]))
        return object() if name in self._installed else None

    def configure_default_packages(self, variables, targets):
        self.configured = True


def load_platform():
    platformio = types.ModuleType("platformio")
    public = types.ModuleType("platformio.public")
    public.PlatformBase = PlatformBase
    exception = types.ModuleType("platformio.exception")
    exception.UserSideException = UserSideException
    stubs = {"platformio": platformio, "platformio.public": public, "platformio.exception": exception}
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(
            "rakwireless_rui3_platform_under_test", os.path.join(ROOT, "platform.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


platform_py = load_platform()

LONG_CORE = folder(74)   # one character over the budget
FITTING_CORE = folder(73)


class BudgetTest(unittest.TestCase):
    def test_same_budget_in_platform_and_packager(self):
        self.assertEqual(platform_py.PACKAGE_PATH_BUDGET, bsp.PACKAGE_PATH_BUDGET)

    def test_stop_prints_cleanly(self):
        self.assertTrue(issubclass(platform_py.WindowsPathLimitError, UserSideException))


class WindowsInstallCheckTest(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ)
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop(platform_py.BSP_DIST_ENV, None)

    def platform(self, core="STM32WLE", core_dir=LONG_CORE, installed=(), platform_dir=ROOT,
                 folders=None):
        cls = platform_py.Rakwirelessrui3Platform
        return cls(core, core_dir, installed=installed, platform_dir=platform_dir, folders=folders)

    def configure(self, p, windows=True, registry=None):
        registry = registry or fake_winreg(0)
        with mock.patch.object(platform_py, "IS_WINDOWS", windows), \
                mock.patch.dict(sys.modules, {"winreg": registry}):
            p.configure_default_packages({"board": "rak3172"}, [])
        return p

    def test_stops_before_install(self):
        p = self.platform()
        with self.assertRaises(platform_py.WindowsPathLimitError) as cm:
            self.configure(p)
        text = str(cm.exception)
        self.assertTrue(text.startswith("framework-rui3-stm32wle cannot be installed with PlatformIO's "
                                        "cache folder\n  %s\\.cache\n" % LONG_CORE))
        self.assertIn("which is 81 characters long", text)
        self.assertIn("at most 80 characters", text)
        self.assertIn("HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Control\\FileSystem", text)
        self.assertIn("PLATFORMIO_CORE_DIR", text)
        self.assertFalse(p.configured)
        self.assertEqual([name for name, _ in p.lookups], ["framework-rui3-stm32wle"])

    def test_each_family_checks_its_own_package(self):
        for core, package in platform_py.CORE_TO_PACKAGE.items():
            with self.assertRaises(platform_py.WindowsPathLimitError, msg=core) as cm:
                self.configure(self.platform(core=core))
            self.assertTrue(str(cm.exception).startswith(package + " cannot be installed"))

    def test_short_cache_folder_elsewhere(self):
        # PLATFORMIO_CACHE_DIR moves the unpacking; the packages folder below
        # the long core folder still fits (74 + 9 is within its 84).
        p = self.configure(self.platform(folders={"cache_dir": "C:\\pio-cache"}))
        self.assertTrue(p.configured)

    def test_long_packages_folder_elsewhere(self):
        packages = folder(85)
        with self.assertRaises(platform_py.WindowsPathLimitError) as cm:
            self.configure(self.platform(core_dir=FITTING_CORE,
                                         folders={"packages_dir": packages}))
        text = str(cm.exception)
        self.assertTrue(text.startswith("framework-rui3-stm32wle cannot be installed with PlatformIO's "
                                        "packages folder\n  %s\n" % packages))
        self.assertIn("at most 84 characters", text)

    def test_first_stm32_package_is_deeper(self):
        # Its deepest paths are 182 characters, which leaves 48 for the cache
        # folder: just enough for the default core folder of the longest
        # Windows user name (20 characters).
        default_core = "C:\\Users\\" + "u" * 20 + "\\.platformio"
        p = self.platform(core_dir=default_core)
        p.packages["framework-rui3-stm32wle"]["version"] = FIRST_STM32_PACKAGE
        self.assertTrue(self.configure(p).configured)

        p = self.platform(core_dir=default_core + "x")
        p.packages["framework-rui3-stm32wle"]["version"] = FIRST_STM32_PACKAGE
        with self.assertRaises(platform_py.WindowsPathLimitError) as cm:
            self.configure(p)
        self.assertIn("which is 49 characters long", str(cm.exception))
        self.assertIn("at most 48 characters", str(cm.exception))

    def test_first_stm32_package_from_elsewhere(self):
        # RUI3_BSP_DIST keeps the file name, and so the depth.
        os.environ[platform_py.BSP_DIST_ENV] = "https://example.invalid/bsp"
        p = self.platform(core_dir=FITTING_CORE)
        p.packages["framework-rui3-stm32wle"]["version"] = FIRST_STM32_PACKAGE
        with self.assertRaises(platform_py.WindowsPathLimitError):
            self.configure(p)
        self.assertEqual(p.lookups, [("framework-rui3-stm32wle",
                                      "https://example.invalid/bsp/framework-rui3-stm32wle-v4.3.0_400.tar.gz")])

    def test_fitting_core_folder(self):
        p = self.configure(self.platform(core_dir=FITTING_CORE))
        self.assertTrue(p.configured)
        self.assertEqual(p.lookups, [])

    def test_long_paths_on(self):
        p = self.configure(self.platform(), registry=fake_winreg(1))
        self.assertTrue(p.configured)
        self.assertEqual(p.lookups, [])

    def test_already_installed(self):
        p = self.configure(self.platform(installed=["framework-rui3-stm32wle"]))
        self.assertTrue(p.configured)

    def test_off_windows_nothing_is_checked(self):
        # Not even the registry: a winreg stub that fails on use proves it.
        registry = mock.Mock(side_effect=AssertionError)
        registry.OpenKey.side_effect = AssertionError("registry read off Windows")
        p = self.configure(self.platform(), windows=False, registry=registry)
        self.assertTrue(p.configured)
        self.assertEqual(p.lookups, [])

    def test_symlinked_package_is_never_unpacked(self):
        p = self.platform()
        p.packages["framework-rui3-stm32wle"]["version"] = "symlink://C:/src/framework-rui3-stm32wle"
        self.assertTrue(self.configure(p).configured)

    def test_looks_up_the_spec_that_would_be_installed(self):
        # With a local dist/ tarball, the release URL is rewritten first, and
        # the installed-package lookup must see the rewritten spec.
        platform_dir = tempfile.mkdtemp(prefix="rui3-platform-")
        self.addCleanup(shutil.rmtree, platform_dir)
        shutil.copytree(os.path.join(ROOT, "builder"), os.path.join(platform_dir, "builder"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        p = self.platform(platform_dir=platform_dir)
        filename = p.packages["framework-rui3-stm32wle"]["version"].rsplit("/", 1)[-1]
        os.makedirs(os.path.join(platform_dir, "dist"))
        open(os.path.join(platform_dir, "dist", filename), "wb").close()
        with self.assertRaises(platform_py.WindowsPathLimitError), \
                contextlib.redirect_stdout(io.StringIO()):
            self.configure(p)
        self.assertEqual(len(p.lookups), 1)
        self.assertTrue(p.lookups[0][1].startswith("file://"), p.lookups[0][1])
        self.assertTrue(p.lookups[0][1].endswith("/dist/" + filename), p.lookups[0][1])


if __name__ == "__main__":
    unittest.main()
