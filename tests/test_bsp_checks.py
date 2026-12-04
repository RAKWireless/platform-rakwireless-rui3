"""
Tests for the Windows-safety checks of `tools/bsp.py package`: path depth
against PACKAGE_PATH_BUDGET, names that differ only in case, device names,
forbidden characters and links, on small synthetic trees and member lists.
The package command runs on a synthetic BSP in place of a GitHub download.
Also that the upstream archive unpacks whole, which those checks rely on.

    python -m unittest discover -s tests
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import bsp  # noqa: E402

BUDGET = bsp.PACKAGE_PATH_BUDGET
FOLDER_BUDGET = BUDGET - bsp.WINDOWS_FOLDER_RESERVE


def path_of(length, stem="cores/nRF5/", ext=".h"):
    """A member name of exactly length characters."""
    return stem + "x" * (length - len(stem) - len(ext)) + ext


def files(*names):
    return [(name, "file") for name in names]


def write_tree(root, names):
    for name in names:
        path = os.path.join(root, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(name)


class DepthTest(unittest.TestCase):
    def test_file_at_and_over_budget(self):
        self.assertEqual(bsp.windows_problems(files(path_of(BUDGET))), {})
        problems = bsp.windows_problems(files(path_of(BUDGET + 1), path_of(BUDGET + 5, ext=".c")))
        self.assertEqual(problems, {"depth": ["%d %s" % (BUDGET + 5, path_of(BUDGET + 5, ext=".c")),
                                              "%d %s" % (BUDGET + 1, path_of(BUDGET + 1))]})

    def test_folder_needs_room_for_a_short_name(self):
        ok = path_of(FOLDER_BUDGET, ext="")
        deep = path_of(FOLDER_BUDGET + 1, ext="")
        self.assertEqual(bsp.windows_problems([(ok, "dir")]), {})
        self.assertEqual(bsp.windows_problems([(deep + "/", "dir")]),
                         {"depth": ["%d %s/" % (FOLDER_BUDGET + 1, deep)]})
        # Also when only a file below it is listed.
        self.assertEqual(bsp.windows_problems(files(deep + "/a.h")),
                         {"depth": ["%d %s/" % (FOLDER_BUDGET + 1, deep)]})

    def test_other_budget(self):
        name = "a/" + "b" * 16 + ".h"  # 20 characters, in a 1-character folder
        self.assertIn("depth", bsp.windows_problems(files(name), budget=19))
        self.assertEqual(bsp.windows_problems(files(name), budget=20), {})


class NameTest(unittest.TestCase):
    def test_case_collision_in_one_folder(self):
        problems = bsp.windows_problems(files("cores/a/SPI.h", "cores/a/spi.h", "cores/b/Print.h"))
        self.assertEqual(problems, {"case": ["cores/a/SPI.h, cores/a/spi.h"]})

    def test_same_name_in_other_folders_is_fine(self):
        # The headers that differ only in case in the real BSPs sit in
        # different folders.
        self.assertEqual(bsp.windows_problems(files("cores/a/SPI.h", "cores/b/spi.h")), {})

    def test_folders_that_differ_in_case(self):
        problems = bsp.windows_problems(files("src/Driver/a.c", "src/driver/b.c"))
        self.assertEqual(problems, {"case": ["src/Driver, src/driver"]})

    def test_reserved_names(self):
        bad = ["x/CON", "x/nul.txt", "x/Com1.tar.gz", "x/LPT9.h", "x/aux.c", "x/PRN",
               "x/COM\u00b9", "NUL/inside.c"]
        problems = bsp.windows_problems(files(*bad))
        self.assertEqual(sorted(problems), ["reserved"])
        self.assertEqual(sorted(problems["reserved"]), sorted(
            ["x/CON", "x/nul.txt", "x/Com1.tar.gz", "x/LPT9.h", "x/aux.c", "x/PRN", "x/COM\u00b9", "NUL"]))

    def test_names_that_only_look_reserved(self):
        fine = ["x/CONSOLE.h", "x/nullable.c", "x/com10.c", "x/aux_data.c", "x/lpt.h", "x/printer.c",
                "x/my.con", "x/a.nul"]
        self.assertEqual(bsp.windows_problems(files(*fine)), {})

    def test_forbidden_characters(self):
        bad = ["x/a<b.h", "x/a>b.h", "x/a:b.h", 'x/a"b.h', "x/a|b.h", "x/a?b.h", "x/a*b.h",
               "x/back\\slash.h", "x/ends.with.dot.", "x/ends with space ", "x/tab\tname.h"]
        problems = bsp.windows_problems(files(*bad))
        self.assertEqual(sorted(problems), ["characters"])
        self.assertEqual(len(problems["characters"]), len(bad))
        self.assertIn(repr("x/tab\tname.h"), problems["characters"])

    def test_dots_inside_names_are_fine(self):
        self.assertEqual(bsp.windows_problems(files("x/.gitignore", "x/a.b.c", "x/.config/y")), {})

    def test_links_and_other_entries(self):
        members = [("lib/libfoo.so", "symlink"), ("lib/copy.a", "hardlink"), ("pipe", "unsupported"),
                   ("lib/real.a", "file"), ("lib", "dir")]
        self.assertEqual(bsp.windows_problems(members), {"links": [
            "lib/libfoo.so (symlink)", "lib/copy.a (hardlink)", "pipe (unsupported)"]})


class DescribeTest(unittest.TestCase):
    def test_listing_is_capped(self):
        names = [path_of(BUDGET + 1, stem="cores/%02d/" % i) for i in range(25)]
        lines = bsp.describe_windows_problems(bsp.windows_problems(files(*names)), max_listed=20)
        self.assertEqual(lines[0], "  paths deeper than %d characters (folders %d) (25):"
                         % (BUDGET, FOLDER_BUDGET))
        self.assertEqual(len(lines), 1 + 20 + 1)
        self.assertEqual(lines[-1], "    ... and 5 more")

    def test_every_kind_has_a_title(self):
        problems = bsp.windows_problems(
            files(path_of(BUDGET + 1), "a/X.h", "a/x.h", "a/CON", "a/b?.h") + [("a/l", "symlink")])
        self.assertEqual(sorted(problems), ["case", "characters", "depth", "links", "reserved"])
        text = "\n".join(bsp.describe_windows_problems(problems))
        for title in ("names that differ only in case", "Windows device names",
                      "characters Windows forbids", "links, or entries"):
            self.assertIn(title, text)

    def test_deepest_path(self):
        self.assertEqual(bsp.deepest_path(["a", "bcd", "abc", "ef"]), {"path": "abc", "length": 3})


class TreeMembersTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bsp-tree-")
        self.addCleanup(shutil.rmtree, self.root)
        write_tree(self.root, ["package.json", "cores/nRF5/main.c", "cores/nRF5/sub/x.h"])

    def test_matches_the_written_tarball(self):
        out = os.path.join(self.root, os.pardir, os.path.basename(self.root) + ".tar.gz")
        self.addCleanup(lambda: os.path.exists(out) and os.remove(out))
        members = bsp.tree_members(self.root)
        bsp.write_tarball(self.root, out, 1700000000)
        written, _ = bsp.tar_members(out)
        self.assertEqual(sorted(members), sorted((name, m["type"]) for name, m in written.items()))
        self.assertEqual(members[0], ("cores", "dir"))

    @unittest.skipUnless(hasattr(os, "symlink"), "no symbolic links")
    def test_symlink(self):
        try:
            os.symlink("main.c", os.path.join(self.root, "cores", "nRF5", "alias.c"))
        except OSError as exc:  # Windows without the privilege
            self.skipTest("cannot create a symbolic link: %s" % exc)
        members = dict(bsp.tree_members(self.root))
        self.assertEqual(members["cores/nRF5/alias.c"], "symlink")
        self.assertIn("links", bsp.windows_problems(members.items()))

    @unittest.skipIf(sys.platform == "win32", "tarfile cannot tell hard links apart on Windows")
    def test_hardlink(self):
        try:
            os.link(os.path.join(self.root, "cores", "nRF5", "main.c"),
                    os.path.join(self.root, "cores", "nRF5", "zz_copy.c"))
        except OSError as exc:
            self.skipTest("cannot create a hard link: %s" % exc)
        members = dict(bsp.tree_members(self.root))
        self.assertEqual(members["cores/nRF5/main.c"], "file")
        self.assertEqual(members["cores/nRF5/zz_copy.c"], "hardlink")


class UnpackTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bsp-unpack-")
        self.addCleanup(shutil.rmtree, self.dir)

    def test_missing_members(self):
        write_tree(self.dir, ["cores/Foo/SPI.h", "cores/Foo/b.h"])
        names = ["cores", "cores/Foo", "cores/Foo/SPI.h", "./cores/Foo/b.h",
                 "cores/Foo/spi.h", "cores/foo", "cores/foo/b.h"]
        self.assertEqual(bsp.missing_members(names, self.dir),
                         ["cores/Foo/spi.h", "cores/foo", "cores/foo/b.h"])

    def test_names_that_differ_in_case(self):
        # Takes the branch of the filesystem it runs on: Linux tells case
        # apart, the macOS and Windows runners do not.
        open(os.path.join(self.dir, "probe"), "w").close()
        case_sensitive = not os.path.exists(os.path.join(self.dir, "PROBE"))
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            for name in ("src/SPI.h", "src/spi.h"):
                info = tarfile.TarInfo(name)
                info.size = len(name)
                tar.addfile(info, io.BytesIO(name.encode()))
        archive.seek(0)
        dest = os.path.join(self.dir, "out")
        with tarfile.open(fileobj=archive) as tar:
            if case_sensitive:
                bsp._safe_extract(tar, dest)
                self.assertEqual(sorted(os.listdir(os.path.join(dest, "src"))), ["SPI.h", "spi.h"])
            else:
                with self.assertRaises(SystemExit) as cm:
                    bsp._safe_extract(tar, dest)
                self.assertIn("lost 1 members", str(cm.exception))
                self.assertIn("\n    src/spi.h\n", str(cm.exception))


class PackageCommandTest(unittest.TestCase):
    """`bsp.py package` on a synthetic nRF52 BSP served in place of GitHub's archive."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bsp-package-")
        self.addCleanup(shutil.rmtree, self.dir)
        self.out = os.path.join(self.dir, "out")
        # The command logs paths relative to the current folder, which needs
        # both on one drive on Windows.
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir)

    def package(self, names):
        def fake_fetch(upstream, tag, workdir):
            root = os.path.join(workdir, "src")
            write_tree(root, names)
            # Packaging adds a flag to the RAK5010's line and stops without it.
            with open(os.path.join(root, "boards.txt"), "w") as f:
                f.write("WisTrioRAK5010Board.build.flags.feature=-DNO_LORA_SUPPORT\n")
            return root, "0123456789abcdef", 1700000000

        stdout = io.StringIO()
        with mock.patch.object(bsp, "fetch_from_github", fake_fetch), contextlib.redirect_stdout(stdout):
            bsp.main(["package", "--tag", "v4.3.0_400", "--mcu", "nrf52", "--out", self.out])
        return stdout.getvalue()

    def test_offending_package_writes_nothing(self):
        # Only depth: the other offences cannot be created on Windows, where
        # this test runs too.
        deep = path_of(BUDGET + 3)
        with self.assertRaises(SystemExit) as cm:
            self.package(["cores/nRF5/main.c", deep])
        message = str(cm.exception)
        self.assertEqual(message, "\n".join([
            "error: framework-rui3-nrf52 @ v4.3.0_400 would not unpack on Windows:",
            "  paths deeper than %d characters (folders %d) (1):" % (BUDGET, FOLDER_BUDGET),
            "    %d %s" % (BUDGET + 3, deep)]))
        self.assertEqual(os.listdir(self.out), [])

    def test_index_records_the_deepest_path(self):
        deep = path_of(BUDGET)
        log = self.package(["cores/nRF5/main.c", deep])
        self.assertIn("Windows-safe; deepest path %d characters: %s" % (BUDGET, deep), log)
        with open(os.path.join(self.out, "bsp-v4.3.0_400.json")) as f:
            entry = json.load(f)["nrf52"]
        self.assertEqual(entry["deepest_path"], {"path": deep, "length": BUDGET})
        self.assertTrue(os.path.isfile(os.path.join(self.out, entry["file"])))


if __name__ == "__main__":
    unittest.main()
