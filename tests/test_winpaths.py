"""
Tests for builder/winpaths.py, the Windows path arithmetic and messages, and
for the core-source walk in builder/frameworks/rui3.py that feeds the object
path check. winreg is replaced by a stub, so everything runs on any OS.

    python -m unittest discover -s tests
"""

import ast
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "builder"))
import winpaths  # noqa: E402

REG_SZ, REG_DWORD, REG_QWORD = 1, 4, 11


def fake_winreg(value=None, kind=REG_DWORD, missing=None):
    """A winreg stand-in holding LongPathsEnabled; missing is "key" or "value"."""
    module = types.ModuleType("winreg")
    module.HKEY_LOCAL_MACHINE = object()
    module.REG_SZ, module.REG_DWORD, module.REG_QWORD = REG_SZ, REG_DWORD, REG_QWORD
    module.opened = []

    class Key(object):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def open_key(root, path):
        module.opened.append((root, path))
        if missing == "key":
            raise FileNotFoundError(2, "The system cannot find the file specified")
        if missing == "denied":
            raise PermissionError(5, "Access is denied")
        return Key()

    def query_value(key, name):
        if missing == "value" or name != "LongPathsEnabled":
            raise FileNotFoundError(2, "The system cannot find the file specified")
        return value, kind

    module.OpenKey = open_key
    module.QueryValueEx = query_value
    return module


def folder(length, prefix="C:\\Users\\"):
    """A Windows-style folder path of exactly length characters."""
    return prefix + "u" * (length - len(prefix))


class ArithmeticTest(unittest.TestCase):
    def test_prefix_lengths(self):
        # \.cache\tmp\pkg-installing-XXXXXXXX\ and \FrameworkRUI3\ + .o
        self.assertEqual(winpaths.UNPACK_PREFIX, 29)
        self.assertEqual(winpaths.INSTALL_PREFIX, 36)
        self.assertEqual(winpaths.OBJECT_PREFIX, 15)
        self.assertEqual(winpaths.OBJECT_SUFFIX, 2)
        self.assertEqual(winpaths.MAX_PATH, 259)

    def test_install_budget_boundary(self):
        # 259 - 29 - 150 leaves 80 characters for the cache folder, which is
        # <core>\.cache by default: 73 characters for the core folder.
        self.assertEqual(winpaths.install_path_overrun(folder(80), 150), 0)
        self.assertEqual(winpaths.install_path_overrun(folder(81), 150), 1)
        self.assertEqual(winpaths.install_path_overrun(folder(67), 150), -13)
        self.assertEqual(winpaths.install_path_overrun(folder(73) + "\\.cache", 150), 0)
        self.assertEqual(winpaths.install_path_overrun(folder(74) + "\\.cache", 150), 1)

    def test_installed_package_path(self):
        # <packages>\framework-rui3-stm32wle\<path>: 259 - 25 - 150 leaves 84
        # characters for the packages folder, 75 for the core folder when it
        # is <core>\packages, so by default unpacking needs more room.
        name = "framework-rui3-stm32wle"
        self.assertEqual(winpaths.package_path_overrun(folder(84), name, 150), 0)
        self.assertEqual(winpaths.package_path_overrun(folder(85), name, 150), 1)
        self.assertEqual(winpaths.package_path_overrun(folder(75) + "\\packages", name, 150), 0)

    def test_install_default_core_folder(self):
        # C:\Users\<user>\.platformio: with 182-character paths (STM32CubeWL
        # Projects/ included) a 20-character user name is the most that fits;
        # with 150 it is 52.
        core = "C:\\Users\\%s\\.platformio\\.cache"
        self.assertEqual(winpaths.install_path_overrun(core % ("x" * 20), 182), 0)
        self.assertEqual(winpaths.install_path_overrun(core % ("x" * 21), 182), 1)
        self.assertEqual(winpaths.install_path_overrun(core % ("x" * 52), 150), 0)
        self.assertEqual(winpaths.install_path_overrun(core % ("x" * 53), 150), 1)

    def test_trailing_separator_is_not_counted(self):
        self.assertEqual(winpaths.install_path_overrun(folder(80) + "\\", 150), 0)
        self.assertEqual(winpaths.install_path_overrun("C:\\", 150), 2 + 29 + 150 - 259)

    def test_object_path(self):
        # <build_dir>\FrameworkRUI3\<source>.o
        build_dir = folder(124)
        self.assertEqual(winpaths.object_path_overrun(build_dir, 118), 0)
        self.assertEqual(winpaths.object_path_overrun(build_dir + "x", 118), 1)
        self.assertEqual(len(build_dir) + len("\\FrameworkRUI3\\") + 118 + len(".o"), 259)

    def test_object_folder_needs_room_for_a_short_name(self):
        # A source a.c deep in folders: its folder, not its own path, is what
        # runs out first.
        build_dir = folder(100)
        self.assertEqual(winpaths.object_path_overrun(build_dir, 140, 136), 100 + 15 + 136 + 12 - 259)
        self.assertEqual(winpaths.object_path_overrun(build_dir, 140, 100), 100 + 15 + 140 + 2 - 259)

    def test_source_depths(self):
        sources = [os.path.join("a", "bb", "c.c"), os.path.join("deep" * 10, "x.c"), "main.cpp"]
        self.assertEqual(winpaths.source_depths(sources), (len(sources[1]), 40))
        self.assertEqual(winpaths.source_depths([]), (0, 0))
        self.assertEqual(winpaths.source_depths(iter(["ab.c"])), (4, 0))


class LongPathsTest(unittest.TestCase):
    def check(self, registry):
        with mock.patch.dict(sys.modules, {"winreg": registry}):
            return winpaths.long_paths_enabled()

    def test_not_windows(self):
        # A None entry makes `import winreg` raise ImportError, as on Linux.
        self.assertIsNone(self.check(None))

    def test_enabled(self):
        registry = fake_winreg(1)
        self.assertIs(self.check(registry), True)
        self.assertIs(registry.opened[0][0], registry.HKEY_LOCAL_MACHINE)
        self.assertEqual(registry.opened[0][1], "SYSTEM\\CurrentControlSet\\Control\\FileSystem")

    def test_disabled(self):
        self.assertIs(self.check(fake_winreg(0)), False)

    def test_other_nonzero_dword(self):
        self.assertIs(self.check(fake_winreg(2)), True)

    def test_missing_value_or_key_is_the_default_off(self):
        self.assertIs(self.check(fake_winreg(missing="value")), False)
        self.assertIs(self.check(fake_winreg(missing="key")), False)

    def test_unreadable_is_off(self):
        self.assertIs(self.check(fake_winreg(missing="denied")), False)

    def test_other_types_are_off(self):
        self.assertIs(self.check(fake_winreg("1", REG_SZ)), False)
        self.assertIs(self.check(fake_winreg(1, REG_QWORD)), False)


class MessageTest(unittest.TestCase):
    def test_install_message(self):
        cache = folder(87, "C:\\Users\\someone\\")
        text = winpaths.install_path_message("framework-rui3-stm32wle", cache,
                                             winpaths.install_path_overrun(cache, 150))
        self.assertTrue(text.startswith("framework-rui3-stm32wle cannot be installed with PlatformIO's cache folder\n"))
        self.assertIn("\n  %s\n" % cache, text)
        self.assertIn("which is 87 characters long", text)
        self.assertIn("at most 80 characters", text)
        self.assertIn("PLATFORMIO_CACHE_DIR or\n    PLATFORMIO_PACKAGES_DIR too, if they are set", text)
        self.assertIn("LongPathsEnabled to 1 in\n    "
                      "HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Control\\FileSystem\n", text)
        self.assertIn("https://learn.microsoft.com/windows/win32/fileio/maximum-file-path-limitation", text)
        self.assertIn("PLATFORMIO_CORE_DIR to a folder such as C:\\pio", text)

    def test_object_message(self):
        project_build_dir = folder(110, "C:\\Users\\someone\\Documents\\") + "\\.pio\\build"
        build_dir = project_build_dir + "\\rak4631"
        overrun = winpaths.object_path_overrun(build_dir, 118, 88)
        text = winpaths.object_path_message(project_build_dir, overrun, "my-sensor")
        self.assertGreater(overrun, 0)
        self.assertIn("would need paths of %d characters" % (259 + overrun), text)
        self.assertIn("\n  %s\n" % project_build_dir, text)
        self.assertIn("is %d characters long; for this environment it can be at most %d."
                      % (len(project_build_dir), len(project_build_dir) - overrun), text)
        self.assertIn("whether\nWindows long paths are turned on or not", text)
        self.assertTrue(text.endswith("  [platformio]\n  build_dir = C:\\pio-build\\my-sensor"))
        # At the suggested limit the objects fit.
        limit = len(project_build_dir) - overrun
        self.assertEqual(winpaths.object_path_overrun(folder(limit) + "\\rak4631", 118, 88), 0)


def load_core_walk():
    """shadowed_core_sources() and COMPILED_EXTENSIONS from rui3.py.

    rui3.py is an SCons script (it needs the build environment as soon as it
    runs), so only these definitions are taken from its source.
    """
    path = os.path.join(ROOT, "builder", "frameworks", "rui3.py")
    with open(path) as f:
        tree = ast.parse(f.read(), path)
    wanted = [node for node in tree.body
              if (isinstance(node, ast.FunctionDef) and node.name == "shadowed_core_sources")
              or (isinstance(node, ast.Assign)
                  and any(getattr(t, "id", None) == "COMPILED_EXTENSIONS" for t in node.targets))]
    namespace = {"os": os}
    exec(compile(ast.Module(body=wanted, type_ignores=[]), path, "exec"), namespace)
    return namespace["shadowed_core_sources"]


class CoreWalkTest(unittest.TestCase):
    def setUp(self):
        self.core = tempfile.mkdtemp(prefix="rui3-core-")
        self.addCleanup(shutil.rmtree, self.core)
        self.walk = load_core_walk()
        for rel in ("main.cpp", "app/system_nrf52840.c", "sdk/modules/nrfx/mdk/system_nrf52840.c",
                    "sdk/very/deep/folder/of/sources/crypto_backend.c", "port/port_asm.asm",
                    "port/startup.S", "include/only_a_header.h", "extra/ble.cc"):
            path = os.path.join(self.core, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()

    def test_shadowed_unchanged(self):
        expected = [os.path.join("app", "system_nrf52840.c")]
        self.assertEqual(self.walk(self.core), expected)
        self.assertEqual(self.walk(self.core, None), expected)

    def test_compiled_sources(self):
        compiled = []
        shadowed = self.walk(self.core, compiled)
        self.assertEqual(shadowed, [os.path.join("app", "system_nrf52840.c")])
        self.assertEqual(sorted(compiled), sorted([
            "main.cpp",
            os.path.join("sdk", "modules", "nrfx", "mdk", "system_nrf52840.c"),
            os.path.join("sdk", "very", "deep", "folder", "of", "sources", "crypto_backend.c"),
            os.path.join("port", "startup.S"),
            os.path.join("extra", "ble.cc"),
        ]))
        deepest, _ = winpaths.source_depths(compiled)
        self.assertEqual(deepest, len(os.path.join("sdk", "very", "deep", "folder", "of", "sources",
                                                   "crypto_backend.c")))


if __name__ == "__main__":
    unittest.main()
