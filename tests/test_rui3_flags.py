"""
Tests for builder/rui3_flags.py: how the BSP's malformed defines reach the
compiler through a generated header.

The toolchain tests compile small files with the pinned GCC 9.2.1 that
PlatformIO installs, and skip when it is not installed: the header defines
exactly the macros -D did, for C, C++ and assembler, without a warning.

    python -m unittest discover -s tests
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "builder"))
import rui3_flags  # noqa: E402

MALFORMED = "RAK3372+RAK5005-O_V1.0"
# The malformed defines of the 4.3.0 recipes, one per family plus the RAK3401.
DEFINES = (MALFORMED, "RAK4631_V2.0+RAK5005-O_V1.0", "RAK3401_V2.0+RAK5005-O_V1.0", "RAK11720+RAK5005-O_V1.0")


class MacroNameTest(unittest.TestCase):
    def test_identifiers(self):
        for name in ("A", "_x", "SUPPORT_LORA", "F_CPU", "ARDUINO_WisCore_RAK4631_Board"):
            self.assertTrue(rui3_flags.is_macro_name(name), name)
        for name in ("", MALFORMED, "RAK4631_V2.0+RAK5005-O_V1.0", "1ABC", "A-B"):
            self.assertFalse(rui3_flags.is_macro_name(name), name)

    def test_the_macro_gcc_defines(self):
        self.assertEqual(rui3_flags.macro_name(MALFORMED), "RAK3372")
        self.assertEqual(rui3_flags.macro_name("RAK4631_V2.0+RAK5005-O_V1.0"), "RAK4631_V2")
        self.assertEqual(rui3_flags.macro_name("RAK11720+RAK5005-O_V1.0"), "RAK11720")
        self.assertEqual(rui3_flags.macro_name("PLAIN"), "PLAIN")
        self.assertEqual(rui3_flags.macro_name("+X"), "")


class SplitDefinesTest(unittest.TestCase):
    DEFINES = [("F_CPU", "64000000L"), (MALFORMED, None), ("QUOTED", '"4.3.0"'),
               ("RAK4631_V2.0+RAK5005-O_V1.0", None), ("SUPPORT_AT", None)]

    def test_only_names_that_are_not_identifiers_move(self):
        cmdline, forced = rui3_flags.split_defines(self.DEFINES)
        self.assertEqual(cmdline, [("F_CPU", "64000000L"), ("QUOTED", '"4.3.0"'), ("SUPPORT_AT", None)])
        self.assertEqual(forced, [(MALFORMED, None), ("RAK4631_V2.0+RAK5005-O_V1.0", None)])

    def test_a_define_whose_macro_is_undefined_stays(self):
        cmdline, forced = rui3_flags.split_defines(self.DEFINES, undefs=["RAK3372"])
        self.assertIn((MALFORMED, None), cmdline)
        self.assertEqual(forced, [("RAK4631_V2.0+RAK5005-O_V1.0", None)])

    def test_a_define_whose_macro_another_define_names_stays(self):
        cmdline, forced = rui3_flags.split_defines(self.DEFINES + [("RAK3372", "2")])
        self.assertIn((MALFORMED, None), cmdline)
        self.assertNotIn((MALFORMED, None), forced)

    def test_nothing_to_move(self):
        self.assertEqual(rui3_flags.split_defines([("A", "1")]), ([("A", "1")], []))


class ForcedHeaderTest(unittest.TestCase):
    def test_text(self):
        text = rui3_flags.forced_defines_header([(MALFORMED, None), ("ODD+NAME", "2"), ("F(x)", "x")])
        lines = text.splitlines()
        self.assertIn("#pragma once", lines)
        # Nothing in it may hide a warning.
        self.assertNotIn("system_header", text)
        self.assertEqual(lines[-3:], ["#define RAK3372 +RAK5005-O_V1.0 1", "#define ODD +NAME 2",
                                      "#define F(x) x"])
        self.assertTrue(text.endswith("\n"))
        # No include guard: it would define one more macro than -D did.
        self.assertNotIn("#ifndef", text)


def toolchain_bin(version):
    """The bin folder of an installed toolchain-gccarmnoneeabi package of
    version, or None."""
    core = os.environ.get("PLATFORMIO_CORE_DIR") or os.path.join(os.path.expanduser("~"), ".platformio")
    packages = os.path.join(core, "packages")
    if not os.path.isdir(packages):
        return None
    for name in sorted(os.listdir(packages)):
        if not name.startswith("toolchain-gccarmnoneeabi"):
            continue
        try:
            with open(os.path.join(packages, name, "package.json")) as f:
                if json.load(f).get("version") != version:
                    continue
        except (OSError, ValueError):
            continue
        path = os.path.join(packages, name, "bin")
        if os.path.isfile(os.path.join(path, "arm-none-eabi-gcc" + (".exe" if os.name == "nt" else ""))):
            return path
    return None


class PinnedToolchainTest(unittest.TestCase):
    version = "1.90201.191206"

    def setUp(self):
        self.bin = toolchain_bin(self.version)
        if not self.bin:
            self.skipTest("toolchain-gccarmnoneeabi %s is not installed" % self.version)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.write("rui3_defines.h", rui3_flags.forced_defines_header(
            [(name, None) for name in DEFINES]))

    def write(self, name, text):
        with open(os.path.join(self.tmp, name), "w") as f:
            f.write(text)

    def tool(self, name, *args):
        run = subprocess.run([os.path.join(self.bin, "arm-none-eabi-" + name)] + list(args), cwd=self.tmp,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout, run.stderr

    def macros(self, lang, source, *flags):
        out, _ = self.tool("gcc", "-x", lang, "-E", "-dM", *(list(flags) + [source]))
        return sorted(out.splitlines())

    def test_the_forced_header_defines_what_the_command_line_did(self):
        self.write("empty.c", "")
        command_line = ["-D" + name for name in DEFINES]
        for lang in ("c", "c++", "assembler-with-cpp"):
            with self.subTest(lang=lang):
                with_d = self.macros(lang, "empty.c", *command_line)
                with_header = self.macros(lang, "empty.c", "-include", "rui3_defines.h")
                self.assertEqual(with_header, with_d)
                self.assertIn("#define RAK3372 +RAK5005-O_V1.0 1", with_d)
                self.assertIn("#define RAK4631_V2 .0+RAK5005-O_V1.0 1", with_d)

    def test_the_forced_header_gives_no_warning(self):
        self.write("use.cpp", "#ifdef RAK3372\nint seen;\n#endif\n")
        _, stderr = self.tool("g++", "-Wall", "-Wextra", "-D" + MALFORMED, "-c", "use.cpp", "-o", "a.o")
        self.assertIn("whitespace after the macro name", stderr)
        _, stderr = self.tool("g++", "-Wall", "-Wextra", "-include", "rui3_defines.h", "-c", "use.cpp", "-o", "b.o")
        self.assertEqual(stderr, "")
        symbols, _ = self.tool("nm", "b.o")
        self.assertIn("seen", symbols)


if __name__ == "__main__":
    unittest.main()
